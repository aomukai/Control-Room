# Independent engineering review — Mycelium storage lifecycle

**Production migration readiness: NO-GO**

The implementation establishes a useful foundation, particularly the centralized store resolver, SQLite backup API, explicit archive member selection, migration journal and Settings integration. However, several failure paths can lose committed memories, activate an outdated copy, invalidate a recovery archive or permit writes to substituted storage.

These are migration blockers. The reported passing test counts do not establish safety under those conditions.

**The runtime implementation also does not prevent further accumulation of agent-generated directories through all normal execution paths.** It inventories a proposed scratch hierarchy without implementing its creation and propagation through the agent runtimes.

## Review scope and evidence

I read both architecture documents before examining the implementation.

The specified inclusive commit range contains seven commits. I included the immediately preceding architecture commit to account for the eight requested commits.

| Commit | Scope |
|---|---|
| `790aecd` | Architecture specification and contract |
| `44e0ba8` | Resolver and manifest layout |
| `9bab2cb` | Root configuration and volume protection |
| `9749c91` | Backup, retention, restore and scheduler |
| `34cc1fc` | Migration and recovery |
| `5fc3b2b` | Dream test fixture compatibility |
| `c430076` | Runtime inventory and cleanup |
| `9179e97` | Settings consolidation and Memories relocation |

The checkout was at `9179e97`.

I used only the explicitly designated scratch directory, `/tmp/control-room-review-9179e97`, for disposable fixtures. I used the available development Mycelium implementation for focused behavioral checks.

I did not migrate any store, restart services, modify repository files, access production database contents, change configuration, operate on existing backups, clean historical directories, commit or push. Disposable review fixtures remain in the scratch directory.

I independently reran the storage JavaScript test file, with **four passing tests**, and performed focused Python probes. I did not rerun the entire reported regression suite.

### Evidence classifications

- **Reproduced** means I observed the behavior with an isolated fixture.
- **Verified by inspection** means the implementation contains a concrete defective execution path.
- **Risk** means failure depends on timing, platform or an environmental condition that I did not reproduce.

All implementation line references below refer to `9179e97`.

---

# 1. Critical findings

## C1. Migration recovery can silently activate an outdated copy

**Verified by inspection — migration blocker**

**References**

- `personal/memories.py:961–986`
- `personal/memories.py:1013–1047`
- `personal/memories.py:1084–1105`
- `personal/tests/test_storage_migration.py:176–191`

The migration journal records `manifest` after the destination copy has been validated and its manifest written, but before the registry switches.

On resumption, a migration in that state skips copying, validation and manifest generation.

Meanwhile, the registry still selects the legacy store. Normal application operations can continue writing to it.

### Failure scenario

1. A mind contains 100,000 memories.
2. Migration copies and validates those memories.
3. The process stops after recording `manifest`.
4. Control Room restarts using the legacy store.
5. Five new memories are captured, alongside new association and provenance records.
6. Migration is resumed.
7. The existing destination is activated without refreshing it.

The activated mind now contains the older state. The subsequent verification does not compare it against the current source.

The original may survive in the migration archive, but the application has silently abandoned committed experience.

The existing interruption test exercises this journal state without introducing intervening writes.

**Required remedy**

Persist a source generation or equivalent consistent snapshot identity. Before switching from any pre-activation journal state, reacquire the writer barrier and establish that the destination still represents the current authoritative source. Rebuild it if necessary. Freeze and report any unexplained divergence.

---

## C2. The migration barrier permits operations to open the old store after activation

**Verified by inspection — migration blocker**

**References**

- `personal/memories.py:205–242`
- `personal/memories.py:392–409`
- `personal/memories.py:1005–1059`
- `personal/memories.py:1803–1816`
- `personal/tests/test_storage_migration.py:215–245`

`Library.open()` resolves the store path and checks that it exists **before** acquiring the migration gate.

A possible interleaving is:

1. A capture resolves the legacy path.
2. Migration acquires the exclusive gate.
3. The capture waits.
4. Migration switches the registry and archives the original.
5. The waiting capture obtains its read gate.
6. It opens the previously resolved legacy path.

The available Mycelium `Store` constructor uses ordinary SQLite connection semantics, which can create a missing database.

This permits recreation of an empty legacy database or writes to the wrong generation.

There is a second race. `migration_plan()` executes before acquiring the exclusive gate. Two simultaneous migration requests can therefore construct equivalent plans. Once the first finishes, the second can enter `_migration_copy()` and unlink the destination that the first migration just activated.

There is also an unsynchronized layout cache. `storage_minds()`, `minds()` and `scan_anomalies()` can write previously queried layout information back into `_layouts` after a migration has switched it.

**Required remedy**

- Acquire the appropriate gate before resolving layout, checking availability or opening a store.
- Re-read and validate the migration plan inside the exclusive operation.
- Prevent stale catalog snapshots from replacing newer layout-cache entries.
- Make ordinary store opens refuse creation of missing registered stores.
- Coordinate root changes, migration, restore and backup through the same operation-management mechanism.

The existing test demonstrates waiting for an already-open handle. It does not exercise a waiting opener or two concurrent migrations.

---

## C3. Restore can destroy committed WAL state and race active writers

**Verified by inspection — migration and restore blocker**

**References**

- `personal/memories.py:869–907`
- `personal/memories.py:761–827`
- `personal/host.py:600–607`
- `personal/tests/test_storage_backup.py:199–216`

`restore_backup()` does not acquire `quiesce()`.

It creates a safety backup and then explicitly removes the target's SQLite journal, WAL and shared-memory files before replacing the database file.

### Failure scenarios

- A capture commits after the safety backup but before replacement. That capture is absent from both the restored store and the safety backup.
- An existing SQLite connection remains open while its database is replaced.
- The process stops after removing WAL files but before installing the restored database.
- The database replacement succeeds but manifest publication or catalog updating fails.

The restore has no durable operation journal and no recovery state machine.

Even if ordinary application usage currently produces relatively little WAL activity, the architecture explicitly requires WAL-safe handling.

**Required remedy**

Implement restore as an exclusive, journalled transaction. Drain all store handles and relevant writers, verify the selected archive, create a verified safety snapshot while still holding the barrier, stage the replacement, establish durable activation and verify normal reopening.

Never remove potentially live SQLite sidecars independently.

---

## C4. Restore trusts the backup index without authenticating the selected archive's contents

**Verified by inspection — restore blocker**

**References**

- `personal/memories.py:741–759`
- `personal/memories.py:798–825`
- `personal/memories.py:876–906`
- `personal/memories.py:1618–1625`
- `personal/public/storage.js:258–269`

The implementation records SHA-256 values for the archive and its members. Restore does not compare the selected archive against those recorded values.

It also does not establish that:

- The archived manifest identifies the requested mind.
- The permanent identity matches the catalog.
- The metadata and manifest agree.
- The declared format is supported.
- The member checksums match.
- There is exactly one regular file for each permitted member.
- The extracted database contains the expected complete Mycelium schema.

The restore compatibility check effectively requires a readable database with a `memories` table, alongside the count queries for `memories` and `links`.

An archive replaced at an otherwise valid indexed path can therefore be accepted if it contains a structurally plausible database under the expected filename.

The subsequent manifest write uses the **current catalog identity**, potentially relabelling unrelated memory as the selected mind.

The archive extraction implementation also falls back to unrestricted `extractall()` on Python versions without the extraction filter. Member validation happens after extraction.

**Required remedy**

Validate the indexed archive digest, exact member set, regular-file types, size limits, checksums, permanent identity, format and schema before proposing activation. Reject duplicate members and unsupported extraction environments. Extract only explicitly accepted files into private staging.

Provide a verified restore preview before operator confirmation.

---

## C5. Storage replacement is detected at startup but inadequately checked during operation

**Reproduced — migration blocker**

**References**

- `personal/memories.py:460–501`
- `personal/memories.py:539–575`
- `personal/memories.py:1180–1190`
- `personal/memories.py:1291–1297`
- `personal/memories.py:1627–1649`
- `personal/memories.py:1803–1816`

The startup implementation records and compares the root's device and inode.

However, `require_volume()` primarily checks the cached startup error and whether the mind directory exists. It does not revalidate the recorded root identity before every write.

It also does not require a valid matching manifest.

### Independent reproduction

Using a disposable mind and the actual development Mycelium implementation:

| Probe | Observed result |
|---|---|
| Temporarily remove the registered mind's manifest | A subsequent capture succeeded |
| Replace the configured root directory while the Library remains running | Creation of another mind succeeded |
| Query volume status after that replacement | Reported healthy |

This directly violates contract §5.4 and decision D9.

The anomaly scanner can recognize a missing manifest while ordinary memory capture continues to accept writes.

**Required remedy**

Revalidate the recorded root and mind-directory identities on every protected operation. Require a valid, matching manifest and catalog binding before opening an existing registered store. Keep missing or substituted storage unavailable until explicitly reconciled.

Use the same guard for creation, backup, migration, restore, discovery and destructive recovery.

---

## C6. Migration archival is neither a guaranteed consistent SQLite archive nor fully recoverable

**Verified by inspection, with WAL and power-loss consequences dependent on timing**

**References**

- `personal/memories.py:973–975`
- `personal/memories.py:1044–1047`
- `personal/memories.py:1107–1135`
- `personal/tests/test_storage_migration.py:193–213`

The migration copy correctly uses SQLite's backup API. The subsequent archive operation uses `shutil.move()` on the main database file and unlinks the original sidecars.

This creates three independent problems.

1. A main database file can omit committed WAL contents.
2. A cross-filesystem move performs a copy followed by removal, without implemented archive integrity verification and durable publication.
3. An interruption after moving the source but before completing the index or journal leaves a `switched` operation that cannot resume, because `migration_plan()` requires the source file to exist.

Migration archives are also indexed with `verified=None`.

This falls short of the architecture's requirement to preserve a recoverable original.

**Required remedy**

Create an independently verified, consistent archive snapshot. Persist its intended location before archival, sync it durably, verify its logical contents, and make archival idempotent across every interruption point.

Record whether the source, staged archive, published archive and catalog index exist independently. Recovery must tolerate an already-completed physical move.

---

# 2. Migration recovery matrix

The current journal establishes useful checkpoints, but it does not provide the complete recovery guarantees described in contract §6.

| Interruption point | Current behavior | Assessment |
|---|---|---|
| During `copy` | Rebuilds the existing target on retry | Partial protection. Target ownership and root identity need stronger validation |
| During validation | `InputError` records `invalid` | Other exceptions can leave `copy`. Recovery still requires stronger target validation |
| `invalid` | Rebuilds the target from the source | Reasonable basic behavior |
| `manifest`, registry still legacy | Reuses the previous destination | **Critical stale-copy defect** |
| Registry committed, `switched` not recorded | Can repeat the registry switch | No durable reconciliation of registry and journal generations |
| `switched`, verification fails | Registry remains switched and the gate is released | **No persistent freeze or controlled rollback** |
| `switched`, archive not started | Can resume if source remains | Basic behavior works in the supplied test |
| Source moved, archive indexing interrupted | Retry requires the now-missing source | **Recovery blocked** |
| Archive indexed, `done` interrupted | Same missing-source dependency | **Recovery blocked** |
| `done` | Further migration normally refused | No comprehensive startup verification of the completed binding |

A further limitation is that the Settings interface offers migration only for legacy minds. A switched mind with outstanding archival or verification work has no corresponding resume control.

**References:** `personal/memories.py:961–1049`, `personal/public/storage.js:126–137`.

The architecture also requires freezing and reconciliation when both locations have acquired writes. I found no implementation of that detection.

---

# 3. High-severity findings

## H1. Manifest integrity, identity and discovery are insufficiently enforced

**Reproduced and verified by inspection**

**References**

- `personal/memories.py:1192–1230`
- `personal/memories.py:1232–1289`
- `personal/memories.py:1627–1667`
- `personal/memories.py:1854–1885`

The manifest includes a store digest, but normal capture changes the store without updating that digest.

**Independent reproduction:** after an ordinary capture, the manifest's recorded store integrity differed from the database's current SHA-256.

That is an important contract inconsistency. A mutable SQLite database needs a defined verification-generation model. Simply rejecting every digest mismatch would reject normal writes under the current design.

The discovery implementation is more concerning:

- It runs automatically during initialization.
- It does not establish full store compatibility or integrity before registration.
- It does not compare the declared digest against a verified snapshot.
- It silently generates a new permanent identity if the supplied identity is invalid or already registered.
- It automatically selects the first adopted mind if the new catalog has no active mind.

In a disposable two-mind fixture, I selected Beta as the active mind, then opened a fresh data root against the same Mycelium directory. It automatically activated Alpha.

The original catalog still retained its own active binding.

**Required remedy**

Define a durable store-generation and manifest-integrity contract. Separate discovery from attachment. Require explicit selection, reject conflicting identities, validate schema and identity before registration, and establish exclusive ownership before permitting writes.

Do not generate replacement identities to resolve recovery conflicts.

---

## H2. Separate Control Room data roots can independently own the same Mycelium

**Verified by inspection**

**References**

- `personal/memories.py:299–325`
- `personal/memories.py:1232–1289`
- `personal/conversations.py:375–388`
- `personal/host.py:1438–1461`
- `personal/host.py:1492–1494`

The existing `personal-host.lock` is scoped to the application data directory.

Two installations using different data roots can point at the same Mycelium root, independently discover the same store, and maintain separate catalogs, migration gates and backup schedulers.

SQLite's own locking provides database-level coordination. It does not coordinate file replacement, archival, registry transitions or separate application policies.

This matters especially for reinstall recovery, separate Mercury hosts and operation against copied application configurations.

**Required remedy**

Establish authoritative registration and writer ownership across hosts. Coordinate the existing host lock with store-level ownership and prevent a second independent binding from becoming writable.

An installation that cannot establish exclusive ownership should offer inspection and explicit recovery only.

---

## H3. Backup verification and retention can give misleading safety guarantees

**Verified by inspection**

**References**

- `personal/memories.py:717–759`
- `personal/memories.py:783–841`
- `personal/memories.py:853–867`
- `personal/tests/test_storage_backup.py:111–167`

There are several good implementation choices:

- SQLite's backup API captures a transactionally consistent database snapshot.
- Archive construction explicitly selects three members.
- Existing backups and neighboring authentication files are excluded structurally.
- Retention excludes migration and pre-restore archives.
- An obviously torn archive is tested.

However:

1. `_verify_archive()` checks database integrity and two counts, without verifying the metadata and member hashes that were just generated.
2. Retention trusts historical `verified` fields without checking that retained archives still exist or remain valid.
3. Publication does not explicitly sync the completed archive and containing directory before indexing and pruning.
4. Retention unlinks historical index paths without revalidating their destination volume and ownership.
5. `backup_status()` includes verified pre-restore snapshots in its ordinary success count and last-backup reporting.
6. Free-space estimation uses the main file size and can underestimate a WAL-heavy database.
7. Backup status does not distinguish an archive that is missing today from one still verified and accessible.

A new backup that is logically incomplete but structurally readable can pass the existing checks and trigger deletion of older, genuinely recoverable archives.

**Required remedy**

Make archive verification independent and comprehensive. Require durable publication before retention. Revalidate retained candidates and destination identity before pruning, and preserve the last demonstrably valid recoverable copy.

Report routine backup success separately from migration archives and restore safety snapshots.

---

## H4. Backup destination handling can silently accept the wrong filesystem

**Verified by inspection**

**References**

- `personal/memories.py:626–675`
- `personal/memories.py:767–785`
- `personal/public/storage.js:217–228`
- `personal/public/storage.js:288–300`

An explicitly configured backup destination receives a volume identity check during backup. This is useful.

Nevertheless:

- The default `M/backups` destination does not receive the equivalent independent protection.
- A legacy mind bypasses the Mycelium volume guard even when its default backup destination is on that missing Mycelium volume.
- Destination directories can be created recursively.
- Saving policy submits the displayed destination again, potentially recording a replacement volume as the new trusted destination.
- Saving the displayed default path changes its treatment into an explicitly configured destination.
- Clearing the field does not reset an existing external destination, because the client omits `root`.
- Per-mind destination directories are not subjected to equivalent canonical-path and volume checks.

A disconnected volume can consequently lead to backups being written beneath an ordinary mountpoint on the OS disk.

**Required remedy**

Separate destination selection from changes to interval or retention. Require explicit acknowledgement when the destination identity changes. Validate the complete destination path and its volume before creating directories or publishing archives.

Implement an explicit reset-to-default operation and display destination availability and physical-drive uncertainty.

---

## H5. Scheduler persistence and single ownership are incomplete

**Reproduced and verified by inspection**

**References**

- `personal/backup_scheduler.py:29–53`
- `personal/backup_scheduler.py:87–111`
- `personal/backup_scheduler.py:121–162`
- `personal/host.py:583–607`
- `personal/host.py:1458–1461`
- `personal/host.py:1492–1494`
- `personal/tests/test_storage_ui.py:180–190`

The scheduler computes its initial next-due time but does not save it during construction.

**Independent reproduction:** constructing a scheduler with an initially empty scheduling directory produced no persistent cursor file.

An installation restarted more frequently than the configured interval can therefore continually postpone its first backup.

Additional issues include:

- The scheduler's `_running` flag coordinates one scheduler object.
- Manual backup routes call the Library directly and bypass that flag.
- Restore and migration are not coordinated with scheduler activity.
- Every host creates a scheduler, including a personal dashboard.
- A failed run advances the ordinary due date.
- A persisted due date can survive an interval change across restart without being recomputed correctly.
- The worker's due calculation occurs outside its exception handler, so certain configuration errors can terminate scheduling.

The test named `test_only_one_backup_scheduler_runs_at_a_time` creates one scheduler and counts one additional thread. It does not attempt a second owner or concurrent operation.

**Required remedy**

Persist the initial due date immediately. Use a single authoritative scheduler owner, including across Mercury-related deployments. Apply a shared durable operation lock to manual and scheduled backup, migration and restore. Distinguish attempted runs from successful backups and implement bounded retry after failure.

---

## H6. Scratch-directory management has no corresponding runtime implementation

**Verified by inspection**

**References**

- `personal/cleanup.py:109–149`
- `personal/agent_sandbox.py:213–237`
- `personal/agent_sandbox.py:319–346`
- `personal/acp_runtime.py:640–641`
- `personal/acp_runtime.py:798–801`
- `personal/acp_runtime.py:869–884`
- `personal/native_runtime.py:755–768`
- `personal/tests/test_storage_runtime.py:53–73`
- `personal/tests/test_storage_runtime.py:123–128`

The accepted contract D8 requires both existing conversation profiles and additional per-mind, per-task scratch directories.

The implementation introduces inventory support for:

```text
<data-root>/scratch/<mind-id>/<task-id>/
```

I found no corresponding production path that allocates these directories and propagates them into agent execution.

The relevant launch implementations were unchanged in this commit series.

| Execution path | Effective temporary storage | Assessment |
|---|---|---|
| Confined IDE | `/tmp` mapped to `/profile/ide-tmp` | Existing profile-based containment |
| Confined non-workspace execution | Ephemeral `/tmp` | No persistent task scratch |
| Native IDE | Profile-based `HOME`, `TMPDIR`, `TMP`, `TEMP` | Cooperative redirection |
| ACP | Existing per-conversation profile and launch machinery | No new task scratch allocation |
| Codex native shell | Existing profile and temporary-directory configuration | No new task-scoped contract |
| New scratch inventory | Enumerates directories already present | No production allocator found |

### Does this prevent further home-directory accumulation?

**No.**

The existing confined execution mechanisms provide meaningful filesystem isolation where Bubblewrap is used. Native execution remains a same-user process capable of writing to other accessible locations.

Changing environment variables directs cooperative tools. It cannot prevent native agents from explicitly selecting other paths.

The proposed per-task directory also has no stable identity propagated through rollover, continuation, recovery or agent instructions.

**Required remedy**

Implement host-owned task scratch allocation and persist its association with the originating task and conversation. Propagate the same directory through native, confined, ACP and continuation paths.

Expose an explicit task-temp variable alongside platform temporary-directory variables and agent instructions. Bind only the required directory into confined execution.

Continue to describe native behavior accurately as cooperative.

---

## H7. Runtime deletion can remove active or recoverable scratch

**Reproduced and verified by inspection**

**References**

- `personal/cleanup.py:144–149`
- `personal/cleanup.py:208–219`
- `personal/cleanup.py:222–250`
- `personal/cleanup.py:263–287`
- `personal/conversations.py:223–265`
- `personal/host.py:375–397`
- `personal/host.py:621–643`

Scratch inventory entries have `conversation=None`.

Classification checks live and resumable protection only when the conversation field is populated.

**Independent reproduction:** a synthetic scratch task listed in both the supplied live and resumable sets was classified as `inactive` and eligible for deletion.

There is a separate fail-open defect in the DELETE endpoint.

The inventory GET path passes `blocked` when conversation recovery state cannot be read. The DELETE path retrieves `_blocked` and discards it, then reconstructs deletion eligibility without that protection.

A previously selected item can therefore become deletable through the endpoint when the host cannot establish whether it is recoverable.

Further risks include the time between inventory validation and recursive deletion, incomplete protection against directory replacement, and the absence of a durable task ownership or pin record.

**Required remedy**

- Bind scratch items to authoritative task and conversation records.
- Refuse deletion whenever lifecycle evidence is incomplete.
- Pass the blocked state through every validation path.
- Coordinate deletion with task startup and recovery.
- Validate directory identity immediately before removal using platform-appropriate mechanisms.
- Protect pinned items and avoid deleting whole profiles where the existing reclamation policy permits only regenerable contents.

Disable the new destructive runtime cleanup capability until these protections are implemented.

---

## H8. New persistent storage roots are outside the existing workspace protection policy

**Verified by inspection**

**References**

- `personal/host.py:1438–1442`
- `personal/workspaces.py:69–77`
- `personal/workspaces.py:115–118`
- `personal/memories.py:427–436`
- `personal/memories.py:579–622`
- `personal/memories.py:642–675`

The host continues to protect the application data root and Mycelium source checkout from workspace grants.

The newly configurable Mycelium root and external backup root are omitted.

An operator can consequently select a persistent memory or backup directory inside an already-granted workspace, or grant a workspace that contains those directories.

That defeats the intended separation between durable memory and agent-editable projects, even for an otherwise confined agent with a legitimate workspace grant.

**Required remedy**

Protect live memory and backup roots against both existing and future workspace grants. Validate overlap in both directions whenever any root or grant changes.

Include the relevant managed runtime, archive and source locations in the conflict policy.

---

## H9. Backup and restore do not provide full installation continuity after loss of the data root

**Verified architectural gap**

**References**

- `docs/architecture/MYCELIUM-STORAGE-CONTRACT.md`, §§1.9, 4 and 7
- `personal/memories.py:725–739`
- `personal/memories.py:798–813`
- `personal/memories.py:869–883`
- `personal/memories.py:1148–1154`

The implementation follows the narrow store-only archive format in contract §7.

An archive contains:

```text
<id>.sqlite3
manifest.json
meta.json
```

This is good for credential exclusion.

However, the contract's data classification also identifies the catalog and conversation state as requiring backup. Those are not included in the implemented backup or covered by another new recovery mechanism.

Loss of the application data root can therefore lose:

- Conversation history.
- Capture receipts and pending delivery state.
- Continuation and recovery state.
- Current active-mind selection.
- Backup indexes and migration journal.
- Installation-owned identity and configuration relationships.

Additionally, restore requires an existing indexed archive, and its safety-backup step requires a present live store.

A fresh installation with only a valid portable archive cannot use this restore implementation directly.

**Required remedy**

Resolve the contract discrepancy explicitly. Provide a separate, consistent and credential-excluding installation-state recovery mechanism, or revise the recovery promise and require an independently verified installation-state backup before migration.

Support deliberate verified archive recovery when the original registry or store is unavailable.

---

# 4. Medium-severity findings

## M1. Filesystem and portability validation is incomplete

**Verified by inspection, with real platform behavior unverified**

**References**

- `personal/memories.py:427–449`
- `personal/memories.py:591–596`
- `personal/memories.py:783–785`
- `personal/memories.py:987–998`
- `personal/memories.py:1223–1229`
- `personal/memories.py:1310–1317`

The implementation calls `os.statvfs()` directly. That API is unavailable on Windows, and the existing `OSError` handling does not catch a missing attribute.

Root planning, migration planning and backup can consequently fail on Windows.

The live-store filesystem check also relies heavily on the directory's permission bits. Presented POSIX mode bits alone do not prove suitable locking, durability or privacy semantics on external and network filesystems.

Other concerns include:

- No comprehensive reparse-point tests.
- Insufficient verification of writable staging and destination permissions.
- No reliable physical-drive independence reporting.
- Backup file permissions depend partly on existing directories and process umask.
- Fixed manifest partial filenames lack exclusive, no-follow creation.
- Insufficient path validation for resumed migration targets.

**Remedy:** use portable capacity checks, enforce appropriate privacy and filesystem capabilities, and test real Windows, Linux and removable-volume configurations.

---

## M2. Migration verification is substantially weaker than the architecture specifies

**Verified by inspection**

**References**

- `personal/memories.py:717–723`
- `personal/memories.py:1063–1076`
- `personal/memories.py:1092–1105`
- `personal/memories.py:1497–1533`
- `personal/memories.py:1618–1625`

The initial copying validation includes integrity checking, memory and link counts and one recall.

Post-switch verification checks filesystem existence, SQLite integrity and the reported layout.

It does not establish:

- Matching permanent identity.
- Matching current manifest fingerprint.
- Expected application and schema version.
- Association ledger preservation.
- Descriptor and provenance completeness.
- Existing active-mind binding.
- Conversation and receipt continuity.
- Successful recall through the normal active service path.
- Resumption of previously outstanding work.

The compatibility check accepts any database with a `memories` table. `minds()` also catches SQLite errors during its count query, allowing some incompatible stores to remain represented.

The migration plan itself lacks the promised backup destination, complete space estimate and proof of the writer inventory.

**Remedy:** define explicit, version-aware invariants for all durable structures present in the source. Verify them against a consistent snapshot before and after activation.

---

## M3. Legacy recovery and deletion can create or remove inappropriate state

**Verified by inspection**

**References**

- `personal/memories.py:1329–1339`
- `personal/memories.py:1416–1428`
- `personal/memories.py:1657–1667`
- `personal/memories.py:1669–1715`
- `personal/memories.py:1725–1753`

Several recovery paths inherited from legacy handling require stronger separation from the new storage model.

- An unbound registered row whose store is absent can result in initialization of a new database during recovery.
- Manifest-directory stores without manifests are not comprehensively reported by the flat-file orphan scanner.
- An orphan found in the separate Mycelium root may be reported even though the ordinary resolver for an unknown scope still selects the data root.
- Startup recovery accepts an absolute target path from a setup marker and removes files without adequately proving that the target belongs to the incomplete creation.
- An unavailable inactive mind can enter the existing destructive anomaly workflow.

These paths need explicit distinctions among missing storage, incomplete installation, orphan recovery and authorized permanent deletion.

**Remedy:** fail closed for missing registered stores. Require verified ownership of setup artifacts and bind recovery actions to the exact anomaly and volume that the operator reviewed.

---

## M4. Mercury's storage projection is incomplete and sometimes misleading

**Verified by inspection**

**References**

- `personal/memories.py:539–577`
- `personal/memories.py:853–867`
- `personal/host.py:370–373`
- `personal/host.py:571–588`
- `personal/host.py:1458–1461`
- `personal/host.py:1492–1494`
- `personal/tests/test_storage_ui.py:160–190`

The new storage endpoint is GET-only, and mutation routes have been added to the existing dashboard-write protection list. Both are positive changes.

However, the projection inherits the cached volume status, incomplete archive validity reporting and scheduling issues.

In particular:

- `available` can remain true for an invalid database that exists.
- `manifest` indicates that a manifest path is defined, rather than establishing manifest validity.
- The reported volume can remain healthy after replacement.
- Backup success can include a pre-restore safety snapshot.
- Per-mind failures are not represented comprehensively.
- A separate dashboard still initializes its own scheduler.
- The endpoint returns considerable installation and journal information beyond the minimal Mercury summary.

I found no end-to-end evidence in this commit series that Mercury retrieves the authoritative projection, follows the configured Settings link, reports connection failure correctly or avoids independently scheduling backups.

The Mercury application itself was outside the reviewed repository scope, so actual consumer behavior remains unverified.

**Remedy:** establish a narrowly defined, versioned projection containing verified effective state. Exercise it through the actual authenticated connection with a separate consumer process.

---

## M5. Settings relocation preserves the principal memory functions, with integration gaps

**Partly reproduced and partly verified by inspection**

**References**

- `personal/public/index.html:44`
- `personal/public/index.html:543–625`
- `personal/public/app.js:406–454`
- `personal/public/app.js:608–624`
- `personal/public/app.js:789–812`
- `personal/public/memory-access.js:102–114`
- `personal/public/storage.js:422–439`
- `personal/tests/test_storage_ui.py:70–131`

The implementation preserves the existing Save memory and Recall controls and their API routes. The sidebar entry and Alt+3 now select the Memories panel inside Settings.

### Independent memory-inspection check

Using a disposable store with two memories and an existing association:

- Search returned both relevant memories.
- Inspection returned the expected memory.
- The association ledger remained unchanged.

This supports the intended non-reinforcing inspection behavior for the tested Mycelium version and fixture.

I found no evidence that the relocated inspection automatically creates experiences or reinforces associations.

There are still integration concerns:

- Memory destination synchronization listens to `mode-change`, but storage-tab selection emits `storage-panel-change`.
- Selecting Memories directly from another Settings tab can leave route synchronization stale.
- The sidebar Memories button is outside the ordinary mode-button selection logic and can retain incorrect pressed-state information.
- Selecting the panel does not explicitly scroll the Settings container to it.
- The migration success message references `result.path`, while `migrate_mind()` returns `target`.
- There is no real-browser regression test covering the complete navigation and memory workflow.

The memory-access synchronization issue warrants testing with two core cards using the same provider, including remembered and temporary decisions.

---

## M6. Deferred attachment and onboarding leave operational recovery gaps

**Verified by inspection**

**References**

- `personal/memories.py:579–622`
- `personal/memories.py:1232–1289`
- `personal/host.py:1385–1392`
- `personal/public/app.js:372–390`
- `personal/public/index.html:543–590`
- `personal/public/storage.js:153–205`

Deferring general attach/detach controls is architecturally manageable if the system remains conservative about registration and recovery.

The current implementation instead combines deferred explicit controls with automatic discovery and adoption.

That creates operational problems:

- A reinstall can automatically activate an unintended mind.
- A copied directory can become an independently writable registration.
- Operators cannot preview and reconcile conflicting registrations.
- Changing a configured Mycelium root is refused once manifest minds exist, without a corresponding implemented relocation route for those minds.
- First-run setup still creates a mind before ordinary Settings access.
- The one-time upgrade notice and deliberate deferral workflow are absent.
- Installation and recovery documentation has not been updated by this series.

An additional UI discrepancy is that the backup interval input has `min="1"` even though the backend supports disabling scheduling with zero.

**Remedy:** implement safe discovery preview and deliberate attachment before relying on reinstall recovery. Administrative detach controls can remain deferred if duplicate writable ownership is independently prevented.

---

# 5. Assessment of test quality

The test suite contains useful behavioral coverage. Its principal weakness is that it exercises successful operations and selected simulated interruptions without adequately testing changes in authority, concurrent execution and durable recovery.

## What the tests establish

| Area | Existing evidence | Assessment |
|---|---|---|
| SQLite migration | `personal/tests/test_storage_migration.py:86–136` | Useful real store migration, recall and subsequent capture |
| Interrupted copying | `test_storage_migration.py:144–159` | Demonstrates retry after a simulated partial file |
| Invalid migration | `test_storage_migration.py:161–174` | Demonstrates handling of an injected validation exception |
| Post-switch writes | `test_storage_migration.py:193–213` | Demonstrates no ordinary fallback after a simulated archive interruption |
| Gate waiting | `test_storage_migration.py:215–245` | Demonstrates waiting for an already-open handle |
| Archive membership | `personal/tests/test_storage_backup.py:54–75` | Useful evidence of structural credential exclusion |
| Torn archive | `test_storage_backup.py:111–127` | Demonstrates rejection of unreadable archive bytes |
| Restore | `test_storage_backup.py:199–216` | Demonstrates basic replacement and recall |
| Memory inspection | `personal/tests/test_storage_ui.py:70–104` | Meaningful association-ledger behavior test |
| Runtime inventory | `personal/tests/test_storage_runtime.py:53–149` | Useful synthetic directory and symlink coverage |
| Settings JavaScript | `personal/tests/storage_settings.test.js:1–45` | Executable module tests using a simulated DOM |

## Where passing tests overstate confidence

### Migration interruption is simulated with Python exceptions

`personal/tests/test_storage_migration.py:25–50` injects `KeyboardInterrupt` and `InputError`.

These tests allow Python stack unwinding and context-manager cleanup. Actual process termination and power loss do not provide those guarantees.

A fresh `Library` in the same Python process also does not exercise process-level locking, runtime shutdown or real startup recovery.

### Conversation continuity is represented by a placeholder

`personal/tests/test_storage_migration.py:65` writes:

```python
b"conversation state"
```

The subsequent assertion at lines 124–127 checks file existence.

This does not establish that genuine conversations can reopen, pending captures remain deliverable, receipts retain their meaning or checkpoints resume correctly.

### Writer inventory is asserted against its own constant

`personal/tests/test_storage_migration.py:96` compares the plan against `MIGRATION_WRITERS`.

That proves the plan contains the configured list. It does not establish that each listed writer actually participates in the barrier.

### Scheduler uniqueness is insufficiently tested

`personal/tests/test_storage_ui.py:180–190` establishes that one newly created scheduler starts one thread.

It does not establish exclusive ownership across two scheduler objects, two hosts, separate data roots or manual and automatic operations.

### Scratch tests manufacture the expected directories

`personal/tests/test_storage_runtime.py:123–128` creates a scratch directory directly before deleting it.

No real agent launch creates that directory during the test. The principal runtime integration requirement therefore remains untested.

### Markup tests establish structure

`personal/tests/test_storage_ui.py:106–131` checks element ancestry, tabs and visibility attributes.

These are reasonable structure checks. They cannot demonstrate that a real browser can navigate, save, search, inspect and return to the previous working context successfully.

The JavaScript tests improve on source inspection by executing the module, but their simulated DOM does not prove browser rendering or the interaction between the complete application modules.

---

# 6. Missing acceptance and failure-path tests

The following tests should be required before migration approval.

## Migration and SQLite

- [ ] Use two distinctly populated minds with different permanent identities, association ledgers, metadata, descriptors and provenance.
- [ ] Use real conversation databases containing messages, capture receipts, pending outbox records and sealed checkpoints.
- [ ] Exercise non-empty WAL files with committed, uncheckpointed transactions.
- [ ] Start a capture after legacy path resolution but before gate acquisition.
- [ ] Submit two simultaneous migration requests for the same mind.
- [ ] Run backup, migration, restore and root configuration requests concurrently.
- [ ] Commit new legacy memories after interruption at `manifest`, then resume.
- [ ] Terminate a disposable child process at every journal and filesystem transition.
- [ ] Interrupt execution between registry commit and journal update.
- [ ] Interrupt archival after the destination exists and after the source disappears.
- [ ] Fail post-switch verification and establish persistent write refusal.
- [ ] Exercise divergent source and destination writes and verify reconciliation is required.
- [ ] Verify failed operations preserve all previously committed state.
- [ ] Test full destination, read-only destination and interrupted cross-filesystem archival.

## Storage identity and reinstallation

- [ ] Disconnect and replace the root while the host remains running.
- [ ] Replace an individual mind directory while retaining the root.
- [ ] Remove or substitute a manifest during operation.
- [ ] Supply duplicate store identities and duplicate permanent identities.
- [ ] Attempt simultaneous attachment from two application data roots.
- [ ] Reinstall with multiple minds where the previously active mind is not alphabetically first.
- [ ] Test malformed, incompatible and unsupported manifests.
- [ ] Test nested roots, workspace overlap, symlinks, Windows junctions and reparse points.
- [ ] Exercise recovery from an archive without the original catalog.

## Backup and restoration

- [ ] Replace an indexed archive with a different, structurally valid archive.
- [ ] Modify metadata, identity or member content while retaining matching row counts.
- [ ] Test duplicate archive members, unexpected members and non-regular members.
- [ ] Exercise missing, disconnected, substituted and full backup destinations.
- [ ] Interrupt archive publication, indexing and pruning separately.
- [ ] Corrupt or remove newer archives before triggering retention.
- [ ] Restore while captures and background processing are active.
- [ ] Restart repeatedly before the first scheduled backup becomes due.
- [ ] Attempt duplicate schedulers and simultaneous manual and scheduled backups.
- [ ] Verify installation-state reconstruction separately from memory-store restoration.

## Runtime and Settings

- [ ] Launch actual confined and native synthetic agents and record their effective temporary directories.
- [ ] Exercise ACP, Codex and Oh My Pi execution paths.
- [ ] Check scratch identity across rollover, continuation and restart.
- [ ] Verify that active and resumable scratch is never eligible for deletion.
- [ ] Make a conversation database unreadable between inventory and deletion.
- [ ] Start a task concurrently with cleanup.
- [ ] Exercise directory replacement between eligibility validation and removal.
- [ ] Perform browser-level Save memory, search, inspection and navigation tests.
- [ ] Exercise memory-access behavior with two core cards using the same provider.
- [ ] Exercise Mercury through its actual authenticated connection, including unavailable Control Room and separate process ownership.

---

# 7. Architecture compliance summary

| Requirement | Assessment |
|---|---|
| Centralized memory-store resolver | Implemented, with concurrency defects |
| Legacy layout support | Substantially implemented |
| Permanent identity preservation | Incomplete during discovery and recovery |
| SQLite-consistent migration copy | Implemented |
| Full writer quiescence | Incomplete |
| Durable migration recovery | Unsafe |
| Preservation of original until verification | Incomplete archival guarantees |
| Live volume substitution protection | Failed independent behavioral check |
| Manifest integrity enforcement | Incomplete |
| Credential exclusion from routine archives | Good structural implementation |
| Verified backup retention | Incomplete |
| Safe restore | Unsafe |
| Durable scheduler | Incomplete |
| Single scheduler ownership | Incomplete |
| Per-task scratch provisioning | Absent from execution paths |
| Active and resumable scratch protection | Failed independent behavioral check |
| Existing profile-based temporary directories | Preserved |
| Memories relocation | Substantially implemented |
| Non-reinforcing inspection | Supported by focused behavioral evidence |
| Mercury read-only summary | Partial |
| Reinstall and deliberate attachment | Incomplete |
| Windows compatibility | Known portability defects |
| Upgrade notice and lifecycle documentation | Incomplete |

---

# 8. Required fixes before production migration

In priority order:

1. **Correct operation locking and store resolution.** Eliminate stale-path opens, duplicate migration execution, stale layout caching and overlapping lifecycle operations.
2. **Complete the migration recovery protocol.** Revalidate pre-switch copies, reconcile catalog and journal states, freeze failed activation, and make archival independently recoverable.
3. **Replace unsafe restore behavior.** Require verified archive identity and contents, exclusive writer coordination, durable staging and journalled activation.
4. **Enforce live volume and manifest identity.** Protect every operation against missing, substituted or conflicting storage.
5. **Guarantee a recoverable original.** Make archival SQLite-consistent and durable across filesystems.
6. **Establish single writable ownership.** Prevent independent catalogs and hosts from adopting the same mind.
7. **Correct backup verification, retention and scheduler persistence.** Ensure failures cannot silently consume the wrong volume or remove the last recoverable copy.
8. **Provide a verified installation-state recovery procedure.** Cover conversations, receipts, registry bindings and recovery checkpoints.
9. **Protect storage roots from workspace grants and unsafe cleanup.** Disable destructive runtime cleanup until eligibility is fail-closed.
10. **Pass real failure-path and concurrency tests.** Include child-process termination, WAL activity, multiple populated minds and actual recovery.
11. **Verify the Mercury deployment topology.** Establish the actual owning host, policy, writer barrier and scheduler for each mind.

The storage migration should remain disabled operationally until these conditions are satisfied.

The incomplete task-scratch implementation must also be addressed before declaring stages 1–6 complete. It can be separated from migration deployment if its destructive controls are disabled and the limitation is explicitly documented.

---

# 9. Non-blocking improvements

Once the safety issues are resolved:

- Improve migration progress, archival reporting and actionable recovery messages.
- Add explicit resume controls for interrupted operations.
- Display effective free space, WAL contribution and physical-drive uncertainty.
- Distinguish routine backups, migration archives and pre-restore safety snapshots.
- Add deliberate archive management with independent confirmation.
- Correct sidebar selection, Settings scrolling and keyboard-navigation details.
- Report partial backup failures per mind.
- Add the one-time upgrade notice and improve first-run configuration.
- Update installation, reinstall, uninstall and disaster-recovery documentation.
- Complete deliberate attach/detach management after safe registration and ownership are established.
- Provide a separate historical runtime-artifact inventory procedure.

Historical agent-generated directories should remain untouched until that separate inventory has been reviewed.

---

# 10. Recommended production verification sequence

This is a proposed future procedure. None of these production operations was performed during this review.

### Phase 1 — Establish the recovery baseline

1. Inventory Ninereeds and Vesta separately, including permanent identities, current authoritative paths and all participating writer processes.
2. Record current catalog bindings, conversation stores, receipts, checkpoints, association counts and relevant metadata.
3. Establish independently verified recovery copies of both memory stores and their installation-owned state.
4. Demonstrate restoration into isolated application data roots.

### Phase 2 — Rehearse the corrected implementation

5. Exercise representative disposable copies at production-like sizes.
6. Run the full migration interruption matrix with actual process termination.
7. Verify WAL consistency, concurrent capture handling and restoration.
8. Test missing and substituted volumes, insufficient space and interrupted archival.
9. Confirm that one scheduler and one authoritative writer binding exist for each mind.
10. Verify both Control Room and Mercury against the rehearsal environment.

### Phase 3 — Obtain explicit production approval

11. Present the exact source, destination, volume identities, archive paths, backup paths, estimated capacity and recovery procedure for both minds.
12. Obtain separate authorization for production backup, service coordination and migration.

### Phase 4 — Controlled activation

13. Migrate one explicitly selected mind at a time.
14. Establish the complete writer barrier.
15. Capture the final consistent source baseline.
16. Copy, validate and durably publish the destination.
17. Switch authoritative registration.
18. Verify identity, recall, associations, provenance, conversation history, receipt continuity and recovery bindings before reopening normal writes.
19. Preserve the original in a verified migration archive.

If verification fails, keep writes frozen. Return to the original only when it is established that the destination has accepted no unique writes.

### Phase 5 — Observation and second migration

20. Observe normal authorized usage and verify the first naturally occurring capture.
21. Confirm successful backup publication and recovery from that backup in isolation.
22. Confirm both interfaces resolve the correct authoritative mind.
23. Repeat the procedure for the second mind after the first has demonstrated stable operation.
24. Retain migration archives until a separately approved retirement decision.

---

## Final verdict

**Production migration readiness: NO-GO.**

The implementation is a credible development foundation, and several happy-path mechanisms are sound. The most consequential remaining defects concern the exact conditions under which durable memory most needs protection: interrupted activation, concurrent writes, unavailable storage and recovery from failure.

The independently reproduced volume and scratch-management defects alone justify withholding production approval. The stale migration-copy and uncoordinated restore paths make that decision unequivocal.

**Keep the production Mycelia in their existing locations until the migration blockers have been corrected and independently retested.**

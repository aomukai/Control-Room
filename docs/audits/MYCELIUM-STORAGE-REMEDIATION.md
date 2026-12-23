# Mycelium storage remediation

Baseline [independent audit](MYCELIUM-STORAGE-AUDIT.md) at `9179e97`. Production migration remains **NO-GO**. Phases 1–5 have been authorized. The latest handover for each finding supersedes earlier checkpoints. Stop for approval before Phase 6.

| Phase | Scope | Findings and prerequisites |
|---|---|---|
| 1 | Storage authority, identity and operation locking | C2, C5, H1, H2, H8. Contain M3 and unsafe operations first. |
| 2 | Migration, journal recovery and archival | C1, C6, M2, M3 and migration integration of C2/C5/H1. Requires 1. |
| 3 | Backup, restore, retention, scheduling and disaster recovery | C3, C4, H3, H4, H5, H9. Requires 1 and the recovery protocol of 2. |
| 4 | Runtime scratch provisioning and safe cleanup | H6, H7. Requires 1 and durable task ownership before deletion. |
| 5 | Settings, Mercury integration, platform compatibility and documentation | M1, M4, M5, M6. Requires verified capabilities from 1–4. |

## Phase 1 handover

The implementation in the commit introducing this ledger is the Phase 1 checkpoint. Find it with `git log --diff-filter=A -- docs/audits/MYCELIUM-STORAGE-REMEDIATION.md`. The audit remains the historical assessment of `9179e97`. Its line numbers and production verification phases refer to that report. This ledger tracks engineering phases separately.

**Deployment remains blocked.** No service restart, production migration, live store enrollment, archive manipulation or historical cleanup was performed. A future first start changes the installation catalog and claims a separate live root. Back up installation state and rehearse that upgrade before authorizing deployment. Rolling back the binary would restore the old unsafe lifecycle endpoints and discovery behavior.

### Finding register

Resolved means demonstrated for the Phase 1 supported local host and cooperating Control Room processes. Partial means safeguards exist but an audit obligation remains. Contained means the operation is suspended and the underlying defect remains open.

| ID | Status | Evidence, remaining work and dependency |
|---|---|---|
| C2 | Partial | Shared barrier covers active store opens, identity guards, creation, switching, rename, policy, backup and status. No layout cache. Phase 2 must plan and revalidate inside the exclusive operation, drain higher-level turns and prove simultaneous migrations safe before re-enabling activation. |
| C5 | Resolved for registered local paths | Root claim, device and inode, directory, database, catalog, manifest and binding checked at use. Replaced or missing files block capture and backup. Legacy stores remain independently usable. See filesystem limits below. |
| H1 | Partial | Explicit preview, no automatic adoption, no identity substitution, permanent identity and manifest fingerprint validation. Generational content verification for migration and backup is outstanding in phases 2 and 3. Explicit reattachment is outstanding in phase 5. |
| H2 | Resolved for a shared local installation and Mycelium root | Exclusive OS lease, one capture worker, durable installation and root ownership, refusal of copied catalogs and foreign claims. Phase 5 must verify real Mercury topology. Independent historical copies on disconnected systems have no global identity authority. |
| H8 | Resolved for host workspace grants | Bidirectional checks for granted workspace trees and extra mount sources. Initial grants, saved grants, new grants, configuration changes and previously indexed archive destinations use the protected trees. Native same-user processes retain their OS privileges. |
| C1 | Contained | Activation suspended. In phase 2 compare a consistent source generation on every pre-switch retry and freeze unexplained divergence. Requires C2, C5 and H1. |
| C6 | Contained | Phase 2 must preserve WAL contents, publish and verify an independent archive durably, and resume after a completed physical move. Requires C1 and M2. |
| M2 | Open | Phase 2 must check associations, descriptors, provenance, schema, active identity, recall, real chat receipts and pending work before allowing writes. Requires H1. |
| M3 | Partial | No startup deletion from setup markers, missing-store initialization or recovery by minting a replacement for a lost binding. Existing unbound legacy files require deliberate selection. Anomaly deletion suspended. Phase 2 must reconcile leftovers and implement safe cleanup with proof of ownership. |
| C3 | Contained | Restore suspended. Phase 3 must implement a barrier-held safety snapshot, staged durable activation and restart recovery using phase 2. |
| C4 | Contained | Phase 3 must verify indexed and member digests, member types, limits, identity and compatibility before preview and extraction. Required before C3 or portable recovery. |
| H3 | Partial | Automatic pruning suspended. Manual snapshots still use the existing allow-list and SQLite backup API. Phase 3 must qualify verification, publication, retention and accurate status before enabling pruning. Depends on C4 and H4. |
| H4 | Partial | Default destination checks live-root authority even for legacy stores. A saved external identity cannot be silently refreshed by resubmitting the same path. Canonical and same-device child checks added. Phase 3 still owns backup-volume registration, reset, removable media, free space and publication safety. |
| H5 | Partial | Host scheduler suspended, including dashboard hosts. Manual snapshots use the lifecycle barrier. Phase 3 must prove one scheduler, durable first due date, retries and catch-up across restart. Depends on H2, H3 and H4. |
| H9 | Open | Phase 3 must provide a separate credential-excluding installation-state recovery plan, portable archive recovery without the catalog, and a restoration rehearsal. Depends on C3 and C4. |
| H6 | Open | Phase 4 must allocate per-task scratch, propagate it into confined and native agents, and retain it through rollover and restart. No historical directory cleanup authorized. |
| H7 | Contained | Host inventory is retained and DELETE refuses all items. Phase 4 must implement durable task ownership, pinning, revalidation and exclusion against startup before enabling deletion. Depends on H6. |
| M1 | Partial | Canonical live paths, single-link checks, real-object identities, private directories and unique manifest staging. Phase 5 still needs portable capacity checks and real Windows, junction, volume and filesystem qualification. |
| M4 | Partial | Active and unavailable status derive from catalog bindings and the live guard. Dashboard scheduling stopped. Phase 5 needs a narrow authenticated projection, correct archive status, configured link and offline consumer tests after phase 3. |
| M5 | Open | Phase 5 must exercise real browser navigation and grant transitions. Existing inspection, association and two-card consent regressions remain relevant. |
| M6 | Partial | Bounded preview replaces automatic adoption. Phase 5 must implement operator selection, ownership transfer, reinstall and onboarding. Depends on H1, H2, H9 and the phase 2 relocation protocol. |

### Ownership and operation order

1. `personal/storage_authority.py` acquires the existing `personal-host.lock` before catalog setup. Linux uses nonblocking flock, Windows uses a byte-range lock. A process-local weak registry shares one authority for the canonical data directory across Library handles. The lease checks PID, directory and lock-file identities. `Conversations` takes a single local HostLease for the capture worker under the same authority. Closing a worker permits its replacement. The OS lock remains held while the installation is in use.
2. The lifecycle barrier is installation-wide. This is deliberately stronger than contract §6's per-mind gate because one installation shares active selection, roots, backup policy and the catalog. Ordinary opens take the shared side before checking personal scope or resolving any path, through connection close. Waiting writers take precedence over new readers. Same-thread nested reads and exclusive substeps work. Reader-to-writer upgrades fail rather than deadlock. Long snapshots can delay unrelated minds.
3. Lifecycle methods use `@coordinated` or `with library.operation()`. Readers use `@reading` or `operation(exclusive=False)`. Never cache a resolved path across this boundary. Root changes and workspace additions synchronize on the workspace registry lock. Obtain the lifecycle barrier before taking catalog write transactions or opening a store. Future recovery must take the exclusive operation before interpreting the journal. Do not use the ordinary ready-store guard to authorize an incomplete recovery.
4. `installation` records a random installation token and data-directory/catalog filesystem identities. `store_bindings` records each scope's layout, slug, permanent identity and directory/database identities. Enrollment runs once for trusted older catalogs. The `storage_enrolled` marker prevents re-pinning a missing or replaced row on restart. Existing unbound legacy scopes may receive their first identity only through deliberate selection. The new records live in the catalog. Existing Mycelium schemas are unchanged.
5. A separate Mycelium root carries a private `.control-room-owner` claim bound to the installation token and root identity. Creation uses exclusive file creation with file and directory sync on Linux. An unclaimed populated directory supplied to a new installation is preview-only. An existing catalog with its recorded matching volume can enroll its prior layout once. A foreign claim, missing original claim or changed volume cannot authorize writes. No automatic takeover, claim deletion or stale-lock timeout exists.
6. Catalog opens after initialization use SQLite URI mode rw. Ordinary memory opens also use existing-only mode rw and bind native Mycelium methods to the connection with row factory and foreign keys enabled. This follows the snapshot adapter pattern to avoid the constructor's create-if-missing DDL. The binding is rechecked after opening. New-store provisioning alone uses the initializing constructor. There is no mutable layout cache.
7. Discovery reads immediate candidates on the selected volume and labels them unverified, invalid or conflicting. It never updates the catalog or selects a mind. Preview cannot establish that a candidate is safe to attach. A copied catalog, unavailable store during first enrollment or interrupted manifest publication can require explicit recovery. Preserve the files and investigate the original binding.
8. Workspace grants protect the data directory, source, live root, backup root and earlier indexed archive trees. Agent mount sources are reserved through the running registry before launch. A running host conservatively retains reservations until restart. The API refuses cross-tree changes before creating destination folders. This does not confine native same-user processes or identify all filesystem aliases such as bind mounts.

### Temporary restrictions and contract deviations

- Migration activation, backup restore, backup pruning and anomaly deletion refuse at the Library entry points. The old bodies are retained behind `@paused` as historical implementation context. **Removing the decorators alone is unsafe.** Replace and requalify the affected paths before enabling them. The host runtime DELETE route is unavailable. Low-level cleanup helpers and original profile housekeeping are unchanged.
- All incomplete storage journal rows block ordinary access to the affected mind. This conservative freeze is stricter than continued operation from a legacy source or a switched target. There is no automatic repair. The dry-run planner cannot authorize recovery of a frozen store.
- Manual backups are available. Automatic scheduling and pruning are off. Settings warns about the suspension. Manual snapshots can accumulate and are insufficient as the sole disaster-recovery mechanism. Existing archives and historical files were left alone.
- The manifest fingerprint authenticates the exact registered manifest against the trusted catalog. The store digest describes the main file at manifest publication only. New manifests label that scope explicitly. Normal writes and WAL growth change live content. A mutable file checksum is not used as a live identity check. A complete logical generation and recovery proof is outstanding. The binding protects against file replacement by identity, not in-place rewriting of a database on the same inode.
- Device and inode are local filesystem evidence. Inode reuse, device renumbering, externally racing same-user filesystem changes, bind aliases, byte-for-byte disk clones and unreliable remote filesystem locks require additional deployment controls or recovery. A completely lost data root on a fresh disk has no external installation anchor. This implementation cannot distinguish it from an intentional new installation in isolation. No ownership override is provided.
- An interrupted creation leaves evidence for inspection. No startup action trusts a marker's recorded absolute path for deletion. Existing read-only offline snapshot attachment remains separate from permanent registration. Selection of existing manifest directories and safe claim transfer are deferred. Back up the catalog and conversation state alongside any rehearsal.

### Verification evidence

Linux, Python 3.12.3 and the available development Mycelium checkout. Temporary home, bytecode suppression, temporary directories, cache, scripts and logs were confined to `/tmp/control-room-phase1-9179e97`. Tests used disposable SQLite stores. No live database, service or external model was needed. The cross-device branch in test_minds was excluded with `CONTROL_ROOM_TEST_SINGLE_VOLUME=1` to avoid creating anything in /dev/shm. Windows branches exercised on Linux do not qualify a real Windows filesystem.

- `personal/tests/test_storage_authority.py` adds 19 behavioral cases. These include a child process attempting the same lease, a second installation pointing to the same root, a copied catalog, a real pre-layout catalog with two distinct populated stores and explicit selection of the second, a waiting opener across two handles, and an exclusive backup waiting for a committed WAL change with a reader holding the old snapshot.
- Other cases cover directory and database substitution, missing or modified manifest and claim, duplicate identity, stale root policy, missing catalog, interrupted journal states, blocked destructive operations, current and historical workspace overlap and mount sources. The two-card consent tests use one destination with distinct decisions and verify that a temporary grant cannot cross cards.
- Focused final run of authority, minds, storage UI, storage backup, workspaces, memory access and agent sandbox modules ran 74 tests, 72 passed and 2 suspended. The two skips are the old restore and pruning success tests. The focused run includes the final enrollment and historical archive protection changes added during the broader run. Counts overlap.
- Repository-level Python discovery under `tests/` passed all 18 tests. Node's test runner passed all 57 tests in `personal/tests/*.test.js`. JavaScript uses simulated host responses and does not establish end-to-end browser safety.
- An intermediate broad run caught an orphan-preview regression and an in-progress lock-name transition between the test parent and its newly started child. Orphan reporting now uses the recorded volume without conferring ownership. Both processes use the original personal-host.lock. Both cases passed on rerun.
- The seven prior migration cases and two destructive backup cases remain in the suite with explicit skips while their operations refuse execution. Their absence is a release blocker. Phase 2 must re-enable and extend all seven migration cases, including actual killed-process recovery. Phase 3 must re-enable and strengthen the two archive cases. Passing refusal tests do not demonstrate recovery.
- Broad regression rerun with `python -m unittest discover -s personal/tests -v` ran 641 tests, 632 passed and 9 suspended, with zero failures or errors. The five additional authority tests added after discovery are included in the final focused run above. The broad run and focused runs are reported separately to avoid double counting. Staged whitespace checks passed.

### Next authorized checkpoint

Stop after the local Phase 1 commit. No Phase 2 work is authorized yet. After approval, begin with the interruption matrix in audit §2 using disposable child processes. Preserve the original and all post-switch writes, establish durable generation tracking, and prove that failed verification freezes access. Keep production migration disabled until the independent recovery, backup, deployment and operator approval requirements in audit §§8–10 have been met.

### Phase 2 context checkpoint

Reviewed references and baseline 910b6ff. No implementation changes or tests yet. All migration, recovery, archival and requalification work remains outstanding. Scratch is /tmp/control-room-phase2-910b6ff.

## Phase 2 handover — migration, recovery and archival

Based on Phase 1 commit `910b6ff5085eb5d67eac3307f27b38a8c8fabdd4`. Locate this checkpoint with `git log --diff-filter=A -- personal/storage_migration.py`. The original audit remains unchanged. **Production migration remains NO-GO.** The confirmed library operation is available for isolated rehearsals. HTTP permits planning only. The Settings activation surface remains disabled. Restore, scheduling, pruning, destructive anomaly handling and destructive runtime cleanup remain suspended.

### Finding register update

| Finding | Phase 2 disposition | Evidence and remaining dependency |
|---|---|---|
| C1 | Resolved for the version 2 protocol | A locked source generation is compared on every resume. A stale pre-switch generation is preserved and recopied. A changed destination or divergence after switch freezes the operation. No fallback or merge. |
| C2 | Resolved for cooperating host writers in migration | The installation barrier precedes planning and remains held through index publication. Two requests serialize. A waiting opener resolves the committed binding. Capture through receipt sealing, processing jobs, simple chat and Dream work hold shared access. Active native turns and starting decisions cause a refusal before copying. Phase 3 must use the same gate. |
| C5 | Phase 1 ownership retained | Catalog, installation, root claim and registered file identities remain authoritative. Migration adds no adoption path or second owner. |
| C6 | Resolved for the version 2 protocol on the tested local filesystem | Two independent SQLite backups, verified archive publication and one index/completion transaction. Pending and published paths are reconciled on restart. Original remains intact. Physical cross-device and power-cut qualification remains a deployment prerequisite. |
| M2 | Resolved for the supported native schema | Application and schema versions, reader support, required columns, foreign keys, full logical contents, provenance, receipts, permanent identity, active registration and normal-path recall are checked. Pending capture was exercised through real worker completion. See limitations below. |
| H1 | Migration portion resolved, overall partial | Manifest bytes, identity, store digest at publication, generations and filesystem pins are verified. Backup, reinstall and deliberate reattachment remain with phases 3 and 5. |
| M3 | Migration reconciliation implemented, overall partial | The retained original is identified separately from an unresolved leftover. Missing or replaced evidence blocks recovery. Stale and failed staging attempts remain diagnostic evidence. No cleanup or automatic adoption is authorized. Historical incomplete operations and anomaly cleanup still require an independently reviewed recovery procedure. |

### Ownership and durable evidence

- `personal/memories.py` takes the Phase 1 exclusive barrier before entering `personal/storage_migration.py`. The dry run uses shared access, reports page count times page size including committed WAL state, two copies plus 1 MiB allowance, destinations and writer inventory. Filesystem free space is an estimate. It cannot reserve capacity or predict journal, quota or catalog overhead. The backup destination is informational. No routine backup is created here.
- Only the explicitly active, identity-bound legacy store can migrate. Resolve from the catalog and validated scope, slug, timestamp and random attempt ID. Never act on an absolute path recovered from journal text. Validate the pinned registration, owner, source, destination root, stage, target file, archive directory and archive file as applicable. A stray destination is never cleared. Duplicate journal claims, incompatible layouts and conflicting index entries require intervention.
- The lease excludes other cooperating processes. The exclusive barrier drains active managed readers and writers. Shared activity covers conversation schema and recovery, outbox selection through capture and receipt, processing jobs, simple chat and dream publication. Startup and polling leave an unavailable mind's outbox alone. A running native turn or decision in the starting state prevents migration. Finish it and retry. New native admission uses the existing identity guard. A long model call may delay an exclusive request.
- A separate SQLite `BEGIN IMMEDIATE` reservation on the source prevents SQLite writers from committing during verification and copying. The backup API uses a distinct reader in a stable transaction. Reservations also protect existing chat, workbench, simple-chat and destination databases during their checks. There is no forced source checkpoint. Target and archive are created independently from the same reader, closed in DELETE journal mode, flushed and reopened.
- Version 2 records SHA-256 over the SQLite schema, application/user versions, encoding and typed logical rows with table boundaries, rowids where applicable and counts. It includes descriptors, association evidence, links, provenance, metadata and any additional ordinary tables. Integrity and foreign keys are checked. The tested Mycelium uses application ID and user version zero. The configured readers, memory and link columns and optional association and descriptor columns must match. Provenance is optional for legacy memories. Existing snapshots must belong to the scope. Recall samples both ends of the ID order without invoking constructor setup or reinforcement. The manifest checksum describes the main file at publication. Normal later captures legitimately change the active store.
- Conversation and workbench state stays under the data root. Compare logical histories and the dream plan digest through handover. Sealed receipts must point to actual memories. Pending work is retained. Production chat databases, accounts and credentials do not enter the migration archive.

### Restart matrix

Use the same confirmed library operation on the same installation to resume a disposable rehearsal. No automatic retry at startup. A pending row fences ordinary store access across process death. Catalog journal updates use FULL synchronous commits. Files and changed destination directories are synced on Linux.

| Durable evidence | Action on retry |
|---|---|
| No migration row | Plan again under the gate. Refuse an existing occupied target. |
| `copy` or `invalid` | Do not trust or unlink partial files. Allocate a fresh hidden directory under M. Keep the old attempt for diagnosis. This includes death during either backup or after manifest creation before the journal commit. |
| `manifest`, catalog legacy | Require exactly one pinned stage or published directory. Recheck identity, manifest and complete target generation. If the authoritative source or history advanced, return an already published directory to its private attempt name, sync and rebuild. Any changed destination blocks the switch. Sync M again after a previously interrupted rename. |
| Catalog switch interrupted | Layout, slug, manifest fingerprint, Phase 1 binding and `switched` journal state commit together. SQLite rolls back to the preceding row or exposes all of the switch. A contradictory catalog or journal is refused. |
| `switched`, pending archive | Require matching source, target and histories. Reopen through Library.open and verify active membership with minds(). Only the exclusive verifier thread can pass the pending fence for this check. On failure the durable row stays switched. Ordinary writes remain blocked. |
| `switched`, published archive | Recognize the pinned archive after the same-directory rename. Repeat verification, including physical digest, sidecar absence and full logical generation. Sync the directory. Refuse missing, duplicate or corrupt evidence. Index the verified archive and mark done atomically. Death during indexing rolls both changes back. |
| `done` | Reject another migration. Normal opens check the catalog binding and verified index evidence. Recheck the retained source generation on first access and after observable changes to main, WAL or journal files. Divergence or loss of the original freezes access. Active writes never redirect to the original. |

### Contract deviations and release limits

1. Contract §6 calls for moving the original. The version 2 protocol **retires it in place** with all SQLite sidecars and publishes a separate verified SQLite archive under M. It never moves a live file across devices. Only directory publication and the archive's final rename occur, both local to M. A completed archive rename with no index is resumable. The original must remain available. Do not manually remove it. There is no authenticated automatic recovery for older journals lacking generation evidence, including a historical move that lost its source. Preserve all candidates for offline reconciliation.
2. In contrast to the §6 interruption table, no managed writes are allowed between switch and verified archive indexing. This is deliberate. An interrupted activation cannot accumulate two managed histories. A failed verification can be retried against unchanged evidence. There is no automatic rollback after the switch. A raw external change to either store after the switch requires independent investigation. Never clear a journal row to force progress.
3. Full scans trade time for proof. Logical comparison establishes preservation, not that every pre-existing memory is semantically correct. Recall is sampled. The implementation assumes compatible SQLite versions, stable local file identities, reliable locks, private directories and honest flush semantics. The retired-source metadata cache is a change detector for ordinary writes. It cannot defend against an adversarial same-user filesystem race or guarantee instantaneous exclusion of unmanaged writers after handover. Keep older binaries and external writers offline. No physical power cut, drive disconnect, real cross-device mount, remote filesystem or Windows durability qualification occurred.
4. Source retention, archive and abandoned attempts consume disk space. No deletion policy is introduced. The independent migration archive is excluded from routine backup status and is insufficient for disaster recovery by itself. Phase 3 must protect migration archives from retention, preserve the installation's catalog and history, and explicitly reconcile retained-source authority during restore. Phase 5 still owns operator-facing recovery and platform qualification.

### Verification evidence

Linux, Python 3.12, development Mycelium and real disposable SQLite databases. Sole scratch directory `/tmp/control-room-phase2-910b6ff` held the temporary home, caches, fixtures, logs and extra rehearsal script. Bytecode writes were suppressed. `CONTROL_ROOM_TEST_SINGLE_VOLUME=1` avoided the separate /dev/shm branch. Cross-root EXDEV and archive ENOSPC were simulated. The tests used real SQLite backup and publication operations. SIGKILL tests exercise abrupt process loss with the kernel still running.

- All seven formerly skipped cases are active, updated for the retained original, private failed staging and stricter write fence. The migration module now contains 22 tests. The child test kills independent hosts during each backup, after manifest commit, after directory rename before parent sync, inside the switch transaction, after its commit, before archive publication, after rename and inside indexing. Each fresh host refused premature capture and resumed to exactly one archive and a readable mind.
- Covered simultaneous requests through two handles, a queued opener, a writer already holding access, a competing raw SQLite writer, a paused worker between committed capture and receipt sealing, an intervening native capture after publication, and recovery of a real pending outbox item. A held WAL reader saw the old generation while the new memory, association and provenance survived in both images opened independently with immutable SQLite connections.
- Failure cases include normal-path reopen failure, same-count content divergence, target substitution, damaged published archive, invalid receipt, unknown user version, failed validation, conflicting journal and catalog, a running turn and late writes to the retired original. The two-populated-store upgrade test explicitly adopts and migrates West, reopens the same permanent identity and refuses East. The two-card cloud memory access tests remain enabled.
- Additional scratch-only checks passed 4/4. A WAL writer held a transaction before migration and committed while it waited. Both snapshots contained the committed change. A late legacy-only capture after switch froze recovery and preserved both histories. Replacing the configured M after manifest commit left the substitute untouched. Removing the retired path by renaming the fixture after completion prevented capture without recreating it.
- Final focused command from personal ran `python -m unittest tests.test_storage_migration tests.test_storage_authority tests.test_storage_backup tests.test_memory_access`. 51 ran, 49 passed and the two Phase 3 destructive cases remained skipped. A separate intermediate simple-chat, selected legacy upgrade and migration run passed 62/62. Repository Python discovery passed 18/18. Node passed 57/57. Counts overlap and must not be added.
- Final full Python discovery against personal/tests ran 661 tests in 261.179 seconds, 659 passed and 2 skipped with no failures or errors. Only the suspended restore and pruning cases were skipped. Staged whitespace checks passed.

### Stop point

Phase 2 ends at this local commit. No production stores, historical files, services or remote refs were changed. Before enabling production migration, require independent review, real volume and power-loss rehearsals, a verified independent disaster-recovery path including catalog and conversation state, and explicit operator approval. Keep production endpoints suspended. Await approval for Phase 3.

### Phase 3 implementation checkpoint

Starting from 7418381. Phase 3 authorized separately. Scratch is /tmp/control-room-phase3-7418381. Version 2 archive verification, destination pins, manual retention, scheduler lease and restore replay implemented in personal/storage_backup.py, storage_restore.py, backup_scheduler.py and Library integration. Eight existing backup tests requalified. Initial new tests for portable recovery and WAL used incorrect fixtures, fixed and passed individually. Child termination, scheduler and hostile archive tests passed. Broad discovery underway. Remaining work includes plan and legacy workbench boundaries, verification of final tests, limitations and commit. Production actions remain off.

## Phase 3 handover — portable recovery and backup policy

Based on Phase 2 commit `7418381dcff0081bbd644019859a66122cfd627b`. Find the Phase 3 commit with `git log --diff-filter=A -- personal/storage_restore.py`. The original audit is unchanged. **Production deployment, migration and restore remain NO-GO.** The host keeps manual backups and policy editing. HTTP restore, automatic scheduling and automatic deletion remain off. No Phase 4 work is included.

### Finding register update

| Finding | Disposition on the supported local rehearsal host | Remaining dependency |
|---|---|---|
| C3 | Resolved for offline restore. The Phase 1 exclusive operation precedes resolution. Safety snapshots, protected staging, fenced multi-database installation, catalog commit, normal reopen and final verification are exercised through interruption. | Deployment qualification and an independently reviewed procedure for conflicting generations. |
| C4 | Resolved for v2. Preview and restore verify the archive digest, exact bounded member set, file type, member hashes, permanent identity, supported schema, logical proofs, receipts and recall. No unrestricted extraction. | A trusted digest must survive separately for fresh recovery. Older v1 archives are preserved and refused by this restore path. |
| H3 | Resolved for explicit library operations. Verified, flushed publication precedes indexing. Confirmed retention revalidates real files, retained points and destination authority. Safety and migration copies do not contribute to routine success. | Automatic pruning intentionally off. Physical durability and capacity qualification pending. |
| H4 | Resolved on tested local storage. Both root choices and per-mind directories carry persistent filesystem pins and random marker files. Explicit empty-string reset is separate from an interval or retention change. | First enrollment requires a correctly mounted destination. Actual removable media, including exFAT, remain unqualified. |
| H5 | Scheduling mechanism resolved. One scheduler per installation lease, durable initial cursor, catch-up, interval changes, failure retry, operation serialization and duplicate-owner refusal. | Production scheduler integration remains suspended until authorized. |
| H9 | Portable single-mind recovery demonstrated without the source store, catalog or index. Rebuilds the active registration and identity, memory, scoped histories, pending work, receipts, checkpoint evidence, historical layout and dream plan. Full installation continuity remains partial. | Machine configuration, workspace grants, provider identities, CLI sessions and credentials must be re-established separately. Reinstall UX and controlled ownership transfer remain deferred. |

### Recovery boundary and archive trust

The v2 compressed USTAR archive extends contract §7 to cover the per-mind state in §1.9. It contains exactly `<scope>.sqlite3`, `manifest.json`, `meta.json` and the declared subset of `chat.sqlite3`, `simple.sqlite3`, `workbench.sqlite3` and `dream-plan.json`. Metadata binds scope, identity ID and name, timestamps, format, kind, application version, memory size and counts, member hashes and generation proofs. The archive hash covers metadata too. Keep the scope and SHA-256 separately on a trusted recovery record. Settings exposes the digest for available routine archives. SHA-256 detects changes against that trusted record. It gives no signer authentication and no confidentiality. Protect the storage medium and the digest record independently.

- The native SQLite backup includes committed WAL transactions. Schema compatibility is checked against the installed native reader and its recognized extensions, including the association ledger and optional provenance. Phase 2 integrity, foreign key, version, logical row and schema proofs and sampled recall apply. Unknown schema variants fail closed.
- The chat projection builds new trusted tables for conversations, turns, native details, provenance, outbox, receipts, memory and lifecycle events, pending decisions, processing jobs and derivations. Running turns and starting decisions defer capture. Sealed receipts must resolve. Simple chat projects only the requested scope. Workbench accepts the historical identity-bound layouts schema from the removed widget implementation. Dream plans must be scoped shadow reports with recognized fields.
- No recursive data-root archive. Pairing files, authentication stores, API credentials, plan account bindings, execution grants, processing settings, remembered cloud consent, runtime profiles, scratch, models, caches, nested backups, other minds' simple chats and provider configuration are outside the portable selection. Conversation text, user memories, tool output and checkpoint payloads remain sensitive. Content deliberately pasted into them is not redacted. Local private rollback images may include installation-specific rows from the affected databases and must stay protected on D.
- A fresh catalog receives the original scope, permanent identity and display name, active selection and a new local binding. It does not import another machine's catalog, device claims, migration journal, archive index, workspace authorizations, scheduler or permissions. Historical transcript and checkpoint records survive. Resuming an actual provider session, executing a continuation or processing a queued job can require new configuration and consent. Rehearse each mind separately. The new installation must not run beside a writable original as a second authority.

### Backup and retention protocol

1. Take the shared installation's exclusive operation before resolving policy or the registered store. Verify Phase 1 bindings and Phase 2 retired-source evidence. Hold SQLite writer reservations across the memory and existing history databases. Application writers, capture through sealing, processing and dream publication are covered by the same barrier. Read and recheck the dream plan digest. This boundary assumes cooperating application writers and private paths.
2. Pin canonical B and its per-mind child independently. A previously registered path must have the same device, inode and marker. An external path must also match settings. Default B validates M even for flat stores. No recursive recreation or fallback after loss. Omitting root changes only policy. Clearing the Settings field selects default B. Keep a backup on a separate **physical drive**. A different path, mount or partition does not establish independence.
3. Estimate space using SQLite page counts, including committed WAL growth. Build and verify raw snapshots in private temporary directories under D so external media see only archive output. This deliberately changes the contract's staging location. The uniquely created partial file and final name remain on the same destination. Reopen and compare the actual archive to the independently computed source and projected-history proofs. Reject duplicate or unknown names, links, nonregular entries, traversal, inconsistent metadata, invalid hashes, truncated gzip or tar data, JSON members over 1 MiB and individual SQLite members of 8 GiB or more.
4. Flush the partial, recheck destination and digest, rename, sync the directory, recheck destination and final digest, then commit a verified index row with FULL synchronization. A crash can leave a partial or a complete unindexed orphan. Neither contributes to success or pruning. Preserve it for inspection. A subsequent verified backup can proceed independently. Scheduled attempts count as successful only if every requested mind produced a verified archive.
5. Status checks current indexed path, size and digest. It separates routine results from pre-restore and migration archives. Full validation runs again before retention. Explicit `prune_backups(scope, confirm=True)` only considers correctly named, verified v2 manual and scheduled snapshots on the selected destination. Reverify the kept set and each candidate before deletion. Corrupt or missing newer files cannot consume the retention allowance. Count defaults to three and never drops below one. A crash after unlink can leave an unavailable index entry. No automatic pruning or historical cleanup was performed.
6. The scheduler uses the existing OS installation lease plus a single in-process owner slot. The durable, flushed cursor in `backup_scheduler.json` distinguishes attempts, successful sweeps, next due and retry. Failure or an empty sweep preserves the successful cursor, with a 15-minute retry bound for overdue work. The worker waits on the deadline or policy wake event. Manual requests and sweeps share the same lifecycle operation. Construction defaults to no thread. No host or dashboard starts a production scheduler.

### Restore rehearsal and restart protocol

Use only disposable, offline fixtures. Capture the scope, the absolute archive path and a separately trusted digest. Retain an independent copy of the media. Ensure the original writer is offline before assuming authority elsewhere. There is no public restore route enabled in this phase.

- For an existing active mind, use `Library.preview_restore(scope, archive)` and review the identity, creation time, logical proof, counts and archive digest. The selected v2 file must belong to the current destination and match its index entry. Pass the reviewed digest to `Library.restore_backup(scope, archive, digest=reviewed_digest, confirm=True)`. The call repeats validation inside the exclusive operation. The existing display name and permanent ID are retained.
- For recovery after loss of D, initialize a new empty Library with its default local root, no attachments and the supported Mycelium implementation. Use `preview_restore(scope, archive, digest=trusted_digest)` and review the same evidence before confirming with that digest. No old catalog, live file or index is needed. Reconstruct one flat mind first. Relocation requires a separate authorized migration. Reject conflicting existing files, unrelated registrations and missing trust evidence.
- On interruption, reopen the same installation and retry the same confirmed operation with the recorded scope and archive path. The catalog and pinned local stage are authoritative once prepared. The protocol never re-extracts a different archive over a pending restore. Do not remove a stage, retire the old source manually, clear a fence or restart an older binary against this state.

| Last durable evidence | Recovery behavior |
|---|---|
| No pending restore | No live replacement has begun. A failed preparation can leave private evidence and a verified pre-restore safety archive. Replan and verify again. |
| `prepared` | The selected contents, private original SQLite images, expected file identities, before and after generations, plan hashes and safety index evidence have been recorded. The journal blocks ordinary access. Compare each file before applying any remaining change. A matching after generation is already installed. Only a matching before generation may be replaced. Unexpected changes freeze recovery. |
| Between database commits | Existing DBs are reserved in SQLite exclusive locking mode. Use SQLite's backup transaction into the existing inode. No independent WAL, SHM or journal deletion. SQLite recovers an interrupted transaction. Newly created files are published by same-filesystem rename and identified by their staged inode. Replay finishes remaining files. Restore the plan separately with its prior version retained locally. |
| Registry transaction interrupted | A fresh installation inserts mind, identity, binding, active selection and pin atomically with `switched`. Existing restore revalidates the same binding. SQLite selects the previous transaction or the whole new one. |
| `switched` | Only the exclusive verifier may reopen the store through Library.open. Validate native schema and recall, every resulting generation, plan, file identities, active permanent identity, Phase 2 retired-source evidence and journal agreement. Failure leaves the fence in place. |
| `done` | Release ordinary access after the durable completion transaction. The archive, pre-restore backup and local recovery evidence remain. A later explicit request is a new restore. |

The logical activation point is the final catalog commit. This differs from migration's directory switch. Existing databases are updated in place under SQLite locking to preserve file identity, WAL recovery and Phase 1 pins. The manifest still describes its original publication generation. The restore journal records the new generation separately. Private original snapshots and a verified safety archive preserve the prior state through activation. There is no claim of atomic cross-file visibility for external SQLite clients that ignore Control Room ownership. Keep such clients closed. An incompatible page size, insufficient space, foreign writer, altered stage, lost catalog or failed device can require manual reconciliation. There is no automatic rollback or merge.

### Verification and limits

Linux, Python 3.12, the development Mycelium checkout and real disposable databases. The sole scratch directory was `/tmp/control-room-phase3-7418381`, with temporary home, cache, test directories, scripts and logs contained there. No production store, service, existing backup, historical file or original audit was changed. No push. The tests that delete or corrupt files create their own disposable specimens.

- Requalified both suspended backup tests using genuine archives. Previously fabricated retention rows were replaced with real verified archives, a corrupted newer file, an unavailable newer file and protected safety evidence. Backup tests also cover substituted roots, a destination swap before publication, missing and replaced per-mind directories, reset, read-only mode, insufficient capacity and original-store WAL commits.
- Adversarial tests recompute the index digest and size after tampering to exercise validation inside the archive. Cases cover duplicate entries, links, unexpected names, traversal, truncation, identity disagreement, unsupported archive version, wrong member digests and a real incompatible SQLite user version with recomputed member checksums. Separate tests cover archive substitution, post-preparation divergence and failed normal reopening.
- Ten SIGKILL boundaries in the committed suite cover partial creation, final publication, index transaction, prepared restore, SQLite application, memory installation, history installation, registry transaction, switched activation and completion transaction. Each interrupted restore rejects capture before replay. Each interrupted publication stays ineligible until another successful backup.
- Additional isolated script `freshkill.py` exercised six fresh-install SIGKILL boundaries from preparation through registry creation and final commit. All recovered both memory and history. The same script applied an OS file-size limit during actual archive output. The resulting EFBIG left the previous indexed archive intact and independently verifiable. Low-space preflight was simulated. Actual device exhaustion, physical cross-volume durability, forced unmount, power failure, Windows and exFAT semantics were not qualified. The broad suite used `CONTROL_ROOM_TEST_SINGLE_VOLUME=1` to avoid writing to /dev/shm.
- Rehearsed recovery with original D moved offline, unrelated secrets beside the store, processing settings, grants, an unrelated simple-chat scope and account binding. Verified the recovered identity, associations, provenance, chat and simple-chat history, sealed receipt, queued outbox, decision checkpoint, scoped layout and dream report. The WAL rehearsal held an older reader through the safety snapshot and released it before SQLite exclusive replacement. A concurrent capture waited and landed on the restored generation.
- Scheduler tests cover a duplicate scheduler object, independent child process, first cursor persistence, catch-up once after simulated downtime, a changed interval, empty sweep failure, concurrent manual backup and disabled policy. The first cross-process assertion looked for the wrong text in the lease error. It now checks the existing ownership refusal and passes.
- Focused final run of storage backup, recovery, UI and authority modules passed 42/42. Repository Python discovery passed 18/18 and Node passed 57/57. These counts overlap broad discovery. UI tests do not establish a full browser or device rehearsal.
- Final full discovery under personal/tests passed all 671 tests in 301.709 seconds with no skips, failures or errors. Staged whitespace checks passed. The original audit matches the Phase 2 baseline.

### Stop point

Phase 3 ends here. Retain the manual-only production policy. Before any live activation, independently review the protocol and rehearse with representative data volumes, real removable devices, filesystem failures and power cuts. Verify trusted digest custody, original-owner shutdown, operator recovery and credential reconfiguration. Allow capacity for retained originals, private stages, incomplete archives and unpruned safety points. No automatic orphan cleanup or downgrade path is supplied. Await separate approval before Phase 4.

## Phase 4 — task scratch and cleanup

Checkpoint on c09f571. Managed runtime admission, propagation, inventory and offline cleanup implemented locally. Initial broad run exposed a stale profile deletion assertion. The multi-mind fixture exposed an outbox worker racing a switch. Recheck active ownership inside the activity gate and verify both fixes before handover.

### Phase 4 handover

Baseline `c09f571c94704f84175d7c48568a1729a74357ca`. The original audit remains immutable. Locate the implementation with `git log --diff-filter=A -- personal/task_scratch.py`. No approval for production deployment, destructive runtime cleanup or the next phase.

| Finding | Disposition | Qualification boundary |
|---|---|---|
| H6 | Resolved for managed task admission and launch. Scratch follows the recorded predecessor across rollover and decision recovery. | Native process cooperation remains necessary. No historical adoption or home sweep. End-to-end third-party provider behavior and Windows require separate qualification. |
| H7 | Unsafe deletion path closed. Verified ownership and confirmed offline Linux removal implemented. Partial pending production qualification. | HTTP DELETE refuses every request. Inventory is read-only. No online reclamation, automatic removal, whole-profile deletion or non-Linux deletion. |

#### Allocation and recovery

- One task starts at an independent managed agent turn. Its first turn UUID is the task ID. Each successor must explicitly continue the latest recorded checkpoint. A later independent request gets its own directory even in the same conversation. The existing per-conversation profile, login, CLI thread and project workspace remain separate.
- D8 uses `D/scratch/<scope>/<UTC timestamp>-<task>/`. The installation owns the catalog row, not the agent. It records the scope and permanent identity, conversation, task and current turn, runtime and preset, timestamps, state, pin flag, directory identities and a random marker. Turn provenance independently carries the task ID. The marker detects accidental replacement, not forgery by a process with equivalent privileges.
- Admission uses the existing installation authority, shared lifecycle gate, active identity guard and chat write transaction before worker launch. There is no second scheduler or ownership lock. The leaf and marker are flushed before admission completes. Chat and catalog commits are ordered but not atomic together. A crash can leave an unowned directory, unmatched running turn or stale lifecycle row. None authorizes removal. Reconcile manually from original evidence. The capture worker now rechecks the active selection inside the shared gate after enumerating a scope, so a queued capture remains with its original mind across a switch.
- Continuation requires matching permanent identity, scope, conversation, current predecessor, runtime, card, checkpoint text, provenance, resumable catalog state and filesystem evidence. A stale or duplicate successor cannot take the same allocation. Existing profile `ide-tmp` is preserved. An old or restored checkpoint without matching local allocation evidence cannot silently acquire another task's scratch. Preserve its transcript and start a separate task if necessary. Phase 3 still excludes disposable directories and local ownership records from portable backup. Recovery of historical checkpoint text does not recover temporary files or an authorized live CLI session.
- Codex, ACP and OMP Workbench receive `CONTROL_ROOM_TASK_TMP`, `CONTROL_ROOM_TASK_ID`, `TMPDIR`, `TMP` and `TEMP`. Guidance separates disposable work from project edits and durable state. Codex also passes the variables to its shell policy. Bubblewrap binds only that task leaf at `/tmp`. The existing workspace grant, read-only policy and independent YOLO controls still apply. A tool may further restrict its own writes. Native execution receives the host path and retains existing host permissions. Native processes can ignore the convention, choose absolute paths, reset their environments or create files elsewhere. This cannot guarantee a clean home directory. Standalone launch helpers without managed admission retain their previous behavior. Text-only chat and tool-free background model processing do not create IDE tasks.

#### Cleanup and refusal semantics

- Inventory joins the catalog with local turn evidence and reports task, mind, conversation, turn, creation, recent use, lifecycle and measured bytes. Timestamps and size are informational. No age threshold confers ownership. Shell process arguments and working directories are supplementary Linux signals. Neither visibility nor absence in procfs proves all descendants have exited.
- A verified successful terminal capture allows completion. An explicit Stop ending in cancellation without a saved checkpoint permits abandonment. Shutdown, failure, interrupted recovery and unsolicited cancellation remain protected. Running turns, pending decisions, continuations, saved checkpoints, pins and missing or inconsistent evidence prevent reclamation. Missing conversation history cannot make the corresponding scratch eligible. Unreadable state blocks cleanup. Whole profiles and historical unowned directories stay inspection-only. Existing profile cache maintenance preserves sessions according to its own policy and now skips linked parent paths.
- The isolated rehearsal calls `cleanup.delete_runtime_items` with the matching Library, exact inventory IDs and explicit confirmation. It holds exclusive lifecycle access and must acquire the host slot offline. It reconstructs inventory and rechecks durable, live and blocked evidence after preflight. Only completed or explicitly abandoned tasks qualify. A batch reports each item independently. `removed` records completed removals and measured bytes, `refused` records protected or unknown selections, and `incomplete` indicates uncertain or partially applied work requiring inspection.
- Linux descriptor traversal checks mount IDs and device/inode identity, rejects symbolic and hard links, special entries, pins and nested mounts, then records deleting and renames the checked leaf under its parent before unlinking. Partial work stays fenced. Never retry an orphan or a quarantine directory by guessing its owner. Protected stores, backups and profiles are outside the task namespace. Existing root separation rules remain in force. Same-user hostile filesystem mutation, detached processes with no visible association, and machine failure during removal are outside the demonstrated guarantees. Require quiescence and independent review before authorizing any destructive use.

#### Verification

Linux with Python 3.12, development Mycelium, real SQLite, Bubblewrap and disposable fixtures under `/tmp/control-room-phase4-c09f571`. Temporary home, caches, logs and test directories stayed under this root. Bytecode was disabled and the existing single-volume test option avoided a separate shared-memory scratch tree. No production services, stores, backups or historical artifacts were operated on.

- A synthetic ACP executable ran through both real native and confined launchers. Its shell child wrote the assigned task ID through the temporary environment and the agent wrote a separate deliverable into the project. A stand-in Codex executable ran through the confined app-server launcher and verified the emitted shell policy. These tests do not operate a live commercial model or establish what every CLI version does internally.
- Real managed admissions covered concurrent workspaces, separate minds under the single-active-mind rule, independent requests in one chat, cancellation, interrupted restart, missing records, changed card and pins. Ripcord, IDE rollover, reply and restarted card routing tests verify allocation reuse. An offline paused task retained both its artifact and SQLite checkpoint.
- Cleanup rehearsals exercised a live host, blocked evidence, retained checkpoints, a detached child with its working directory in scratch, links to persistent data, directory substitution during validation, mixed removal and refusal, an injected unlink failure and a competing installation startup. A successful fixture removal left the memory and profile intact. Startup waited on the exclusive operation. No real device removal, privileged bind-mount attack, power-loss, Windows host, browser workflow or full vendor CLI qualification was performed.
- The initial stale assertion was corrected to check that the untouched profile survives. The capture-worker switch race did not recur. Focused final run passed 104/104. Personal Python discovery passed 681/681 in a run started before the last checkpoint test and hardening. All personal test modules rerun on the final code in three isolated groups passed 243 + 231 + 208 = 682/682, including all ten task scratch tests. Repository Python passed 18/18, Node passed 57/57 and both edited JavaScript modules passed syntax checks. Counts overlap. No thread exceptions or tracebacks in the final logs. Staged whitespace checks passed and the original audit matches Phase 3.

### Phase 4 stop point

**Production remains NO-GO.** Keep runtime DELETE and automatic destructive cleanup disabled. Independently qualify offline quiescence, failure recovery and supported platforms before exposing any destructive operation. Preserve earlier deployment restrictions. No Phase 5 work or push. Await separate approval.

## Phase 5 — operator management, portability and consistency

Based on `f21ad5856be37e5676a01867cc69a047731e4448`. Find the local implementation with `git log --diff-filter=A -- personal/storage_platform.py`. This handover supersedes earlier status entries. No production authorization follows from a test pass.

### Reconciliation with the original audit

| Finding | Disposition after Phase 5 | Remaining boundary |
|---|---|---|
| C1 | Resolved in the tested v2 protocol | Locked source generation and stale destination refusal. No production activation. |
| C2 | Resolved for cooperating writers | Installation lease and operation barrier span admission, migration, archive, restore and offline cleanup. External writers require operational quiescence. |
| C3 | Resolved for offline v2 restore | Recovery replay and safety copy tested. Live restore remains gated. |
| C4 | Resolved for v2 validation | Full archive validation before use. Require independent digest custody for fresh recovery. Unsupported older formats stay intact. |
| C5 | Resolved on tested local storage | Directory, store, catalog and volume pins. Actual removable devices and Windows remain unqualified. |
| C6 | Resolved in the local WAL and interruption rehearsals | Physical cross-volume durability and power loss remain open. |
| H1 | Partial | Verified local bindings, deliberate selection, bounded preview and identity preservation. No import from an untrusted manifest or orphan, new ownership transfer or globally authoritative copy detection. |
| H2 | Resolved within one local ownership domain | No duplicate writable registration through discovery. Independent disconnected installations and actual multi-host deployment require operational review. |
| H3 | Resolved for explicit verified publication and retention | Automatic pruning off. Attempt outcome and current usable archive count reported separately. |
| H4 | Resolved for rehearsed destinations | Original folder required after enrollment. First enrollment, real device loss and exFAT remount behavior require qualification. |
| H5 | Mechanism resolved offline | One scheduler owner and persistent cursor tested. Production scheduling remains disabled. |
| H6 | Resolved for managed runtimes | Native scratch remains cooperative. Full CLI and OS matrix pending. |
| H7 | Partial | Offline guarded Linux helper only. Runtime DELETE and production destructive cleanup disabled. Detached tool quiescence remains operational. |
| H8 | Resolved for host-mediated workspace and extra mount grants | No claim of containment for same-user native processes. |
| H9 | Partial | Portable single-mind recovery rehearsed. Reinstallation with original data works. Independent credentials, grants, CLI sessions, operator recovery and transfer remain external prerequisites. |
| M1 | Partial | Portable free space and filesystem filters implemented. Physical drive independence, ACLs, junctions, removable media, real Windows/exFAT and power failure unqualified. |
| M2 | Resolved for the tested native schema | Full migration verification remains separate from the lighter live Settings check. |
| M3 | Partial | Missing and incompatible stores fail closed, orphan locations and setup markers are reported, unsafe deletion implementation removed. No general reconciliation or disposal procedure for ambiguous historical artifacts. |
| M4 | Control Room side implemented, overall partial | Actual Mercury client tested against paired loopback. Consumer UI and connection handling in the other repository still required. |
| M5 | Resolved for the enabled workflows | Real Firefox navigation, save, recall and inspection, grant synchronization and migration preview tested. Execution UI intentionally absent while gated. |
| M6 | Partial | First-start selection, notice, deliberate local adoption and same-installation reopen supported. Foreign reattachment, attach/detach and manifest-root relocation remain unsupported. |

### Operator contract and safeguards

- Before starting a mind, **Storage and discovery** opens the same storage and backup panels used in Settings. Choose a canonical absolute private folder, check capacity, and confirm before saving. New stores use the chosen location. Existing legacy stores stay put. A one-time legacy notice is browser-local and can be deferred. Another browser, cleared site storage or blocked browser persistence can change notice behavior. The default remains the installation data folder.
- **Preview existing minds** scans immediate children of the selected directory or configured root. Unbound flat files and incomplete directories are reported. Foreign SQLite preview requires a checkpointed offline file, immutable read, compatible reader/schema and SQLite integrity. Candidate metadata remains untrusted. The preview never claims a folder or authorizes a write. Conflicting identities, unsupported versions and foreign ownership cannot be resolved by changing the display name.
- Setup lists original registered scopes, rechecks the selected store at admission, shows the path and identity in confirmation and preserves an existing identity. A verified unbound legacy row receives its first identity only on explicit adoption. An already active installation does not re-run adoption. Restoring an old unbound registration via the anomaly dialog is distinct from archive restore. Missing volume, file substitution, lost binding and incomplete setup do not authorize replacement or deletion. Unknown files require independent recovery review. Anomaly deletion always refuses. The old unreachable unlink code and unused browser request were removed.
- Preserve the original data directory, registry, independent live root and backups when removing the application. The catalog location and filesystem pins deliberately prevent opening a copied installation as another writer. Reinstalling the program against those same original paths differs from recovering a lost installation. Keep original-owner shutdown and trusted portable recovery as prerequisites for recovery on another system. A manifest alone cannot recover conversation state. No removal workflow was added. README now describes these limits and corrects the former copied-directory recovery advice.
- The Mycelia panel separates root availability, current registered identity and store checks, incomplete setup and migration/restore journal state. Only the journal operation, scope, state and update time are exposed here. The host serializes lifecycle work, so this is a snapshot after acquiring the gate, not a live percent-complete feed. Preview returns the actual source, target, required/free bytes, archive and backup paths, conflicts or refusal. No success message is inferred from the estimate. Changing a live manifest root is blocked by the form and backend. No second relocation algorithm was introduced.
- Routine attempts record kind, time and outcome in installation-local `backup_attempt`. While holding the exclusive gate, the initial row conservatively describes an interrupted attempt until successful publication updates it in the same transaction as indexing. Ordinary failures record failed. A pre-restore image cannot replace routine success. The newest usable routine recovery point requires an indexed verified archive on the current enrolled destination with matching size and recomputed SHA-256. The Settings digest check does not re-extract every archive. Restore and retention still perform full validation. Large inventories can take time. An unenrolled default is identified separately from a verified destination. Old or inaccessible archive paths remain visible as unavailable. Interval zero is supported and saving policy cannot start scheduling.
- Settings hides management forms on a personal dashboard and clears stale healthy data on request failure. Runtime inventory shows lifecycle evidence, size and times. The browser has no runtime deletion request, even for obsolete eligibility data. Backup controls show manual-only operation. No production activation, restore, pruning, scheduling or destructive cleanup endpoint was enabled.
- Memory navigation synchronizes the sidebar state, scrolls the Settings section into view, and refreshes temporary memory destination selection on panel changes. A switch reloads the application to discard stale view bindings. Save memory, Recall and inspect continue to use the existing routes. No direct editing or correction workflow was added.

### Mercury handover

The separate checkout's `mercury/control_room.py` implements `ControlRoomClient._connection` and `request`. It reads the existing browser pairing database and uses the paired loopback host and cookie. No dedicated storage consumer was found. No file in that checkout was changed.

1. In Mercury, use the client configured for the authoritative Control Room installation, not an execution dashboard. Add a client method calling `request("GET", "/api/storage/summary", timeout=...)`. This intentionally narrows contract §8.5.1's generic `/api/storage` route. The existing full route remains for Control Room Settings. Version 1 has no write method, journal details, archive paths, hashes, pairing keys or access grants. The existing pairing credential has broader operator privileges. A read-only endpoint does not attenuate that credential.
2. Validate version 1 and the required fields. Display `myceliumRoot`, `volumeAvailable`, backup root and enrollment, interval, retention, disabled scheduling/pruning, and each mind's availability, recovery requirement, destination availability, unavailable archives, last attempt and usable recovery point. Treat missing configuration, unsupported versions, malformed responses, pairing errors, timeouts and disconnection as unavailable. Never infer a healthy default from stale success.
3. Open `settingsUrl` in the paired browser after validating its origin against that same configured loopback connection. The link contains no credentials. It targets `/#storage-settings`. Do not create a Mercury registry, scheduler, storage write proxy or local fallback. Live Mercury dashboard rendering, reconnection UX and multi-process deployment topology remain unverified.

### Platform limits

- Root planning, migration estimates and both backup capacity checks use `shutil.disk_usage`. An unsupported API or unavailable volume produces a refusal. Linux identifies the actual directory mount using its descriptor mount ID and mountinfo. Unknown and network filesystems, tmpfs and live exFAT are refused. Local filesystem names are prerequisites only. Overlay persistence depends on the backing deployment. Use persistent, owner-private storage. Linux exFAT is conditional for archives only, with private mount masks, marker files, stable device/inode identities, real file and directory sync and no substitution fallback. Changed identities after remount can require manual recovery.
- Windows uses volume APIs for the local fixed NTFS default. Independent new roots and archive publication refuse pending privacy and directory durability qualification. Existing path and reparse protections remain. No physical-drive independence claim follows from differing logical device numbers. Real Windows ACLs, junctions, actual removable media, exFAT, cross-volume transfer, forced unmount, full devices and power interruption require separate qualification.

### Evidence and release boundary

All new disposable fixtures, scripts, profiles, caches and logs were under `/tmp/control-room-phase5-f21ad58`. Linux, Python 3.12, development Mycelium, real SQLite, single-volume mode. No live service, production store, historical artifact, existing archive or original audit was changed. No push.

- Focused operator, UI, minds, backup, authority and Mercury tests passed 82/82. Full personal Python regression passed 690/690 in three isolated groups (266, 221 and 203). Repository Python discovery passed 18/18. Node passed 60/60. Focused counts overlap the full suite. No skips or thread exceptions in the final grouped Python logs. JavaScript syntax checks and staged whitespace checks passed. The audit matches the Phase 4 baseline.
- Eight new paired HTTP tests cover setup, selected adoption, unavailable or incompatible legacy data, rename/reopen, foreign preview, relocation refusal, stale or interrupted status, substitution, safety snapshots, production gates, incomplete markers, permission and platform refusals. The external client test used `MERCURY_TEST_CLIENT` pointing to the existing separate checkout's `mercury/control_room.py`. A child process used the real client and disposable pairing database, fetched v1 and reported 503 after the test server stopped. No Mercury application deployment was exercised. An extra scratch rehearsal preserved a same-catalog manifest identity, refused a changed identity name and reported interrupted indexing after reopening with the previous recovery point intact.
- `personal/tests/storage_firefox.py` passed against an actual ephemeral host and headless Firefox 162 with a new profile, using browser DOM interactions via Marionette. It exercised the pre-mind panel, fresh creation, legacy notice via cleared browser preference, deferral, sidebar and Alt+3, scroll and selection, manual submission, query and inspection, manual backup, disabled cleanup, deep link, capacity check and migration refusal. Run from a private TMPDIR with the development Mycelium source set. The browser check does not emulate physical input, every operating system or a live model. The real association ledger test checks non-reinforcement separately. Node tests use a simulated DOM for temporary grant release, stale load errors, migration target and cleanup gating. Static markup checks alone supply no behavioral evidence. Filesystem type and missing capacity errors in platform tests are simulated.
- Earlier runs exposed routing fixtures with placeholder tables. Those tests now construct the required read schema. A run that loaded the earlier catalog initializer and later backup code failed on the new attempt table. Results above are from fresh processes after both changes. An initial browser run found a disconnected response being translated to a second HTTP error. After preserving the existing broken-connection handler, Firefox and all 13 operator/Settings Python tests passed again without host tracebacks. The broad run preceded this last exception-routing adjustment.

**Production remains NO-GO.** Keep earlier safety gates in place. Independent deployment review, supervised ownership transfer and recovery, environmental qualification and Mercury consumer integration remain outstanding. Stop here for separate approval before Phase 6. No reasoning-effort configuration changes.

## Integration candidate — the storage work ported onto the stable release

The Option A integration candidate lives on `rehearsal/storage` in the `/tmp/cr-rehearsal` worktree.
It is the stable release commit `e45a942` plus the twelve storage commits `66fd015..09c2fd0`, with the
storage work that landed on `main` after that series ported on top as a single change. `main` is at
`e945fa3`, 25 commits ahead of `origin/main` (`9446389`).

Ported from `main`: `personal/storage_backup.py` verbatim from `a2d68ee`, `personal/memories.py`,
`personal/storage_migration.py`, `personal/storage_authority.py`, `personal/backup_scheduler.py`,
`personal/storage_recovery.py`, the new `personal/recover_storage.py`, the new
`personal/tests/test_storage_lifecycle_e2e.py`, the storage test updates,
`Library.adopt_backup_destination` (`personal/memories.py:1031-1035`, verbatim from `main`), the three
adoption tests in `personal/tests/test_storage_backup.py` (now byte-identical to `main`'s copy), and
`host.py`'s S1 bounded discovery (`discover_storage`, `DISCOVER_DEADLINE = 5.0`, the `verify` field on
`POST /api/storage/discover`). Adoption stays a library surface: no route, no button.

Excluded, each verified with `git merge-base --is-ancestor <commit> e45a942` reporting a non-ancestor
(so `main`-only):

- `695efc9` release installation, build handshake and activation, with its `adopt` HTTP route, its
  **Adopt this folder** button, contract §5.5 and the Phase 7 register. The candidate is
  handshake-free: no `X-Control-Room-Build`, no `GET /api/version`, no `/api/activation/*`.
- `599de8f` provider-aware reasoning effort.
- `f21ad58` task-scratch turn-ownership binding.

Consequence for this document: the Phase 7 register and `MV-1`–`MV-6` describe release and handshake
work that is **not** in the candidate, and Phase 8's handshake prose does not apply either. Phase 8's
storage findings do, because their code is ported; the reconciliation is:

| Finding | Disposition in the candidate | Evidence |
|---|---|---|
| MA-1 | Resolved — the migration archive is stat'ed, not trusted from the index row | `storage_migration.migration_archive_state`; `test_storage_recovery` |
| MA-2 | Resolved for the library path; HTTP activation still gated | `storage_recovery.recover`/`discard` through `Library.recover_migration`; `POST /api/storage/migrate` still refuses |
| MA-3 | Resolved — `scan_anomalies` reports a `migration` kind, so the 409 lease check covers it | |
| MA-4 | Resolved — the durable `storage_retirement` row shares the migrate-`done` transaction | |
| MA-5 | Resolved — a substituted or unmounted root produces the designed refusal | `_check_root` / `_mount_mycelium_root` |
| A1 | Resolved, fail-closed — `reserve_mounts` keys on the canonical `(st_dev, st_ino)` identity | shared `own_data_root` helper in `personal/tests/support.py` |
| A2 | Resolved — `_check_root` preserves the claim's message | |
| A3 | Resolved — a `manifest` kind reports unregistered manifest directories | |
| A4 | Resolved — `_initialize` records the identity after the claim | |
| A5, A6 | Deferred, documented — unchanged | |
| A7 | Deferred, documented — the blind spot is now stated in contract §5.4 | the manifest member bytes are hashed and compared with the catalog fingerprint on a gated access, `personal/memories.py` ~544-549 |
| S1 | Resolved — bounded discovery, `quick_check` preview, 5 s deadline off the request thread | `POST /api/storage/discover` |
| S2 | Resolved — `_strays` classifies the folder; adoption proceeds on archives alone or refuses naming what it found | `test_adoption_refuses_a_folder_that_is_not_only_archives` |
| S3, S5 | Deferred, documented — unchanged | `POST /api/storage/backups` answers `Unknown backup action.`; retention only through `Library.prune_backups(confirm=True)` |
| S4 | Resolved — the notice is acknowledged on the storage-review click, not when the dialog opens | `personal/public/storage.js` |
| S6 | Open — external; no Mercury consumer exists in that checkout | |
| B-1 | Resolved — `storage_backup.require` gives backup and restore their own refusal message | |
| B-2 | Resolved — an unreadable cursor is quarantined and the scheduler starts empty | |
| B-3 | Contained, documented; reconciled in contract §7 | publish verifies under `TemporaryDirectory(dir=lib.root)` (`storage_backup.py:443,478`), preview at `:573`, `storage_restore.prepare` at `storage_restore.py:77` |
| B-4 | Resolved — an empty sweep records success; the due time is `min(nextDue, retryAt)` | |
| B-5 | Deferred, documented; reconciled in contract §7 | the digest comes from the `backup_index` row, validation recomputes `meta.json` from the same bytes, a fresh recovery needs an externally supplied digest, and `public/storage.js:284` tells the operator to keep it separately |
| B-6 | Deferred, documented — `backup_status()` still hashes every archive under the barrier | |
| R1 | Resolved — a fenced partial removal is its own inventory item with a guarded offline retry | `test_runtime_recovery.py:100` |
| R2 | Resolved — the lost duplicate-successor race reports a distinct, stable diagnostic | `test_runtime_recovery.py:135` |
| R3, R4 | Contained and deferred, unchanged | `DELETE /api/storage/runtime` untouched, `cleanupEnabled: False` |

Contract corrections made while porting, each checked against the candidate code rather than `main`'s
text:

- §5.4 gains the A7 paragraph: the binding proves *which* directory a path resolves to, not its
  contents, and a consistent in-place rewrite of a store file is the documented blind spot.
- §7 backup step 1 stages the snapshot under the data root `D` rather than on the destination
  filesystem, and step 3 verifies in a scratch directory under `D`. `lib.root` is the data root `D`,
  constructed at `personal/host.py:1503`.
- §7's restore sentence staged under `M` and claimed a staging space check. It now stages under `D`
  and drops the claim: no restore path performs a capacity check. `capacity()` is used only at
  `memories.py:843` (relocation probe), `storage_backup.py:441-442` (backup staging) and
  `storage_migration.py:283`.

Evidence, all from `/tmp/cr-rehearsal` with
`CONTROL_ROOM_MYCELIUM_SOURCE=/home/aomukai/Ninereeds/Mycelium`, `PYTHONPATH=personal` and the
development Mycelium interpreter. No production service or data root, no push.

- `python -B -m unittest discover -s personal/tests` — 717 tests, `OK (skipped=1)`, 350 s. The whole
  candidate suite, green after the continuity correction below.
- `test_storage_backup.py` — 12 tests OK (8 before the port), `test_storage_migration.py` — 24 OK.
- Green earlier on this branch: `node --test personal/tests/*.test.js` 60 pass,
  `test_storage_lifecycle_e2e.py` 9 OK, `test_storage_operator.py` 8 OK 1 skipped,
  `test_storage_recovery.py` 10 OK, `test_backup_scheduler.py` 13 OK. The port's last edits touched no
  JavaScript.
- Development-instance relocation proof on a disposable copy of the authoritative Ninereeds store
  (`/tmp/cr-dev/ninereeds/data`, port 8899, candidate code): the host returned the 16 recent heads and
  all 16 exist in the authoritative store; a fresh marker was captured and recalled; the host was
  stopped and `Library.set_mycelium_root("/mnt/data/cr-rehearsal-minds")` then
  `Library.migrate_mind(scope, confirm=True)` completed; the journal recorded `history.chat_unresolved`
  equal to the authoritative store's 84 pre-existing dangling receipts; the host restarted on the
  relocated store and recalled the marker (16 heads, marker first, `inspect` 200, text matches). No
  receipt was marked and no production store changed.

### Continuity correction: a pre-existing receipt gap is preserved, not refused

The stable release refused **any** sealed conversation receipt with no matching memory — in migration
`continuity` ("A sealed conversation receipt has no matching memory.") and in backup `check_history`
("Unresolved conversation receipt."). The authoritative store legitimately carries 84 such receipts:
bench maintenance pruned the captures while older turns still reference them. The refusal blocked the
real store.

Both sites now record that pre-existing gap instead of refusing it. Migration writes it under
`history["chat_unresolved"]` (`storage_migration.continuity`); the existing
`history != detail["history"]` comparison plus a new `require_receipts_preserved` call in the final
loop of `migrate` then enforce preservation, not a gap-free history: every receipt the source resolved
must still resolve against the destination and the unresolved set must be identical. Backup records it
as `proof["chat.sqlite3"]["unresolved"]`; `validate` recomputes the proof from the archive's own bytes,
so the archive must carry the same gap. The key is written **only when non-empty**, so an archive or
history an earlier release wrote still re-validates.

The new migration refusal is unreachable end to end: `migrate` holds both history stores under
`BEGIN IMMEDIATE` and byte-verifies the destination memory store against the source proof before the
final loop, so no concurrent writer can change a receipt between the two reads. It is an explicit,
redundant guard, which is why its regression test drives the gate directly with two real databases
rather than corrupting a live migration.

Production remains **NO-GO** for this candidate until the operator approves it.

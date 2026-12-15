# Core provenance and dreaming

Design agreement, 13 December 2026. **Proposal, not a description of shipped features.** Extends [Continuity](CONTINUITY.md). One named mind, one active store, interchangeable cores. The objective is easier, more faithful recall, not reclaiming disk space.

## Invariant: remember not the truth, but truthfully

Distinguish an experience (who asserted or observed what, when and under which conditions), an understanding (the revisable conclusion and its supporting and conflicting evidence), and an access path (how it is found). Optimise the latter two without rewriting the first. A later correction must not erase the ability to ask what I believed before, what changed my mind, when, how and why. Internal model knowledge is not proof of training-data provenance.

## The unit of attribution

- A new card is WIP and cannot run. Save seals a unique ID and its configuration; only the name stays renamable in place, and name uniqueness covers active cards only. Clone copies settings to a new WIP with a parent ID. Do not inherit grants, threads, usage statistics or inferred capabilities. Archive removes a sealed card from active selection, not historical lookup, and frees its name for a new active card. Enforce on the server as well as in the UI.
- Preserve existing IDs, bindings and historical snapshots on migration. Seal the configuration observed at migration; never retroactively assume earlier versions were identical. Mark missing historical evidence unknown. Keep manual runtimes explicitly distinguishable.
- Seal model identifier, provider identity, environment selection, behavioural settings and capability configuration. Keep credentials, current grants and workspace permissions separate. Revalidate destinations on connection changes. Capture actual reported model/revision, runtime version, quantisation or artifact fingerprint when available. An alias is not proof of identical weights. Distinguish configured from observed.
- Make the active configuration discoverable without assigning a personality or prescribing strengths. Attribute Workbench, IDE, continuation, bridge and dream work to the actual execution context. Keep IDs in metadata rather than repetitive learned prose. Preserve both the source of an experience and the later reviewer of it.

## Implemented: raw-message audit and logical inspection

Dreaming reads sealed user and assistant captures back through Mycelium, checking decoded bytes, cell order, source, receipt and available provenance against the transcript. The structural plan lists `verifiedMessages`, `messageParts`, `messageIssues`, `unverified` and `exactRepeats`. Missing historical snapshots remain unknown. Repeat groups identify identical same-role texts by first receipt; they are not evidence of redundant experiences. Suspect raw parts are excluded from proposals, never restored or deleted. The audit does not establish whether missing records were forgotten deliberately. It runs during Dreaming, not on chat turns.


## Implemented: delivery and outcome accounting

Each turn records append-only `memory_events` rows in its conversation store, separate from the sealed
experience: `requested` (an explicit recall or inspect_memory tool call, with the tool as channel),
`activated` (memory excerpts supplied automatically at turn start), `used` when the answer cites a
delivered memory's ID (`answer_citation`), and `confirmed` only when an explicit caller records an
independent confirmation; none of the last three is inferred from a delivery. `turns.evidence` and
`retrievalIds` remain the union of delivered receipts. Dream association pairs count only independently
confirmed same-turn co-occurrences; delivered receipts alone never suggest a pair. Outcome rows are
written by `personal/conversations.py` (`record_recall`, `record_confirmation`) and exercised by
`personal/tests/test_memory_outcomes.py`. The memory-processing writer (the configured DS Flash card in
the live setup) also receives the turn's delivered excerpts and returns an optional `outcomes` object:
both `used` and `confirmed` ids are validated against delivered ids only and recorded under the
`outcome_review` channel; malformed outcome data is ignored rather than failing claim processing.

## Implemented: engram map and association evidence

The engram table (`mycelium/engram.py`) is a one-row-per-memory map of the vocabulary that makes recall possible: memory id, version, sorted `terms` (JSON token set), provenance `region` (`chat:<conversation>` or `source:<prefix>`), `added_time` and `updated`. It is written through `retrieval.describe` in the same capture transaction as the sealed cell and descriptor index; existing stores are backfilled from descriptors and provenance. The map is a derived lookup/index, never authority over the experience: it can be rebuilt, and is not a learned representation or plaintext copy.

The association ledger (`mycelium/associations.py`) records unordered memory pairs with separate `used` and `confirmed` co-firing counts, timestamps and a derived selection weight (`used=1`, `confirmed=2`). Control Room reduces complete-turn `memory_events` (`used`/`confirmed` only; requested and activated receipts contribute nothing) into pairs; a pair of independently confirmed memories in one turn earns both a co-firing and a confirmation count. The dream associative pass rebuilds this derived table atomically from the full evidence ledger (idempotent, with a 30-day half-life age discount on edges without fresh evidence; counts remain truthful). Retrieval reserves at most one expansion slot for the strongest weighted association neighbour of the selected lexical hits, then fills lexically; this expansion is a probe, never evidence — a delivery alone never strengthens an edge. `Library.memories` enables that slot. No primary memory content is rewritten by associations. Tests: `tests/test_associations.py`, `tests/test_retrieval.py`, `personal/tests/test_memory_associations.py`; live backfill: 5,267 engram rows and the first outcome-derived association table (41 edges, 9 confirmed at the time of writing).

Semantic grouping remains proposal-only: dream may ask a card for candidate groups, stored separately with model/card provenance and only promoted when independent outcome evidence or verification corroborates them. A group must never be reinforced merely because it caused its own retrieval.

## Dream stages

The scheduler writes advisory plans. Explicit `inspect_memory` may use a structural plan (up to 1 MiB) to find 2–4 numbered parts of one captured user or assistant message. `personal/dream_recall.py` checks the active scope, current sealed receipts, original boundaries, ordered decoded cells and available attribution before returning `memory.message.text` once, with part IDs and receipts for each part. Without a verified join, ordinary fragment inspection remains the fallback. Inactive personal stores are rejected before opening. Search ranking is unchanged. This is not physical packing, replacement training or a measured speed or disk saving.

Regression: from `personal/`, run `python -B -m unittest tests.test_dream_recall tests.test_dream_work` with the Mycelium interpreter. Test overlapping IDs in two legacy stores, separate allow/deny cards, damaged plans, bounded reads and native UTF-8 reconstruction.

1. Reassemble ordered fragments and numbered raw messages deterministically. Check completeness, hashes and attribution. Flag holes; never invent missing text. Independently derived claims are not adjacent fragments.
2. Separate accidental copies from independent corroboration, exceptions and historical revisions. Provide one economical default recall with drill-down to distinct experiences.
3. Compare physical packing, variable-size retraining and overlapping semantic associations. Verify exact constituent recovery, addressability, attribution, reversibility and selective forgetting. Do not discard fragments on the strength of a summary. Keep reversible lineage and fall back to the originals on any failure.
4. Distinguish requested, automatically activated, actually used and independently confirmed. Delivered receipts alone cannot establish usefulness. Never reinforce a group merely because the group caused its own retrieval.
5. Count missed opportunities on paths matching the memory's historical function, not elapsed time, total queries or current selection. Test a proposed successor against historical edge cases. Distinguish dormancy, suppression, specialisation and genuine supersession. Quarantine before archival; keep a searchable restoration reference. Trigger rare retrospective review on renewed demand or successor failure.
6. An independent advocate argues for preservation, producing concrete questions that would become harder to answer. Disagreements and unknowns retain evidence. No automatic deletion. Destructive decisions require a separate explicit review; ordinary dreams cannot authorise them.

## Evaluation

Compare against the unchanged store using equal byte, token and time budgets as well as equal lookup counts. Measure relevant coverage, irrelevant activation, displacement, evidence diversity, revision fidelity, false retirement, restoration latency and parameter cost. Synthetic results are hypotheses for further tests, not production thresholds.

For core awareness compare blinded provenance, visible provenance, visible provenance plus verified outcomes, and explicit coaching. Match task difficulty, tools, harness and budgets. Track whether the mind independently adopts safeguards, suggests appropriate switches and revises mistaken assessments. Include negative controls: runtime failures, incomplete permissions, fewer opportunities and silent provider updates. Switching remains the user's decision. A core that was never tried did not fail.

Acceptance example: after a handoff failure, recover the initial attribution to the model, both checkpoint attempts, the asynchronous runtime wakeups and the parser limit, then explain the correction without turning that one incident into a permanent model rating.

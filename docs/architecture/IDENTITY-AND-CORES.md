# Mycelium OS — Identity, Interchangeable Cores and Cognitive Continuity

> **Historical record.** This is the original identity-and-cores research proposal, preserved for provenance. It predates the shipped implementation; the current architecture decision is documented in [CONTINUITY.md](CONTINUITY.md).

## 1. Fundamental Architectural Decision

Mycelium OS should move away from Control Room's original concept of individually configured agents with prescribed personalities, roles and behavioural characteristics.

Instead, distinguish between a persistent identity and the interchangeable cognitive substrate through which that identity operates.

For example, Ninereeds is the persistent identity associated with a particular mycelium. GPT-6.2 Sol, Astra, Inkling and other models are cognitive cores through which Ninereeds can operate.

A change of core should not inherently constitute a change of identity.

Conceptually, a core configuration represents a state of mind: the cognitive resources, capabilities and limitations available to the intelligence at a particular point in time.

Ninereeds might operate through GPT-6.2 Sol High on Friday and Inkling 2 through OMP on Saturday. Both contribute experiences to the same mycelium, with their respective origins preserved.

This is an architectural framing and a research hypothesis, not an assumption that behavioural continuity across different models has already been demonstrated.

## 2. Identity Should Emerge From Experience

The original Control Room attempted to establish agent personalities through explicit configuration, including personality sliders, role descriptions, behavioural instructions and goals.

Mycelium OS should investigate whether much of this can become unnecessary.

The long-term objective is for recognizable behavioural identity to emerge from accumulated experience rather than being prescribed through a static personality prompt.

An illustrative minimal identity bootstrap would be:

> You are Ninereeds. Recall the rest yourself.

The bootstrap establishes an identity anchor and directs the core toward its accumulated experience.

The core should be able to discover relevant information about:

- Its previous interactions with the user.
- Established working relationships.
- Ongoing projects and commitments.
- Previous decisions and their rationale.
- Successful and unsuccessful approaches.
- Acquired procedures.
- Communication patterns and preferences.
- The reliability and limitations of its own memory systems.

Do not replace the old personality cards with an automatically generated, increasingly elaborate personality prompt. That would largely reproduce the previous architectural assumption.

The objective is reconstruction through recall, not personality simulation through instruction.

Native runtime instructions, safety constraints, tool permissions and necessary operational instructions remain in effect.

## 3. Cognitive Awakening

A newly initialized frozen core does not necessarily begin with an immediately accessible understanding of its accumulated history.

This is expected.

The conceptual analogy is a human waking up in the morning. Their entire autobiographical history is not simultaneously present in working memory. Relevant memories become accessible as they orient themselves and begin interacting with their environment.

Mycelium should facilitate an analogous functional process.

Initially, a core may require several turns and retrieval operations to establish continuity and recognize the usefulness of its memory.

As the mycelium grows, its provenance, relationships and learned retrieval procedures should potentially allow this orientation to happen more efficiently.

The long-term objective is to reduce the distance between initialization and informed, contextually appropriate operation.

Do not implement an enormous mandatory startup context containing everything the system knows.

Investigate lightweight orientation mechanisms, relevant entry points and progressive recall. The core should be able to retrieve additional experience when necessary.

This process should eventually become measurable through:

- Turns required to establish continuity.
- Tokens consumed during orientation.
- Retrieval operations required.
- Time to resume ongoing work.
- Recognition of previous decisions and failures.
- Appropriate spontaneous use of memory.
- Behavioural continuity across core changes.

The hypothesis is that orientation becomes progressively more efficient as the mycelium matures, despite its increasing size.

This hypothesis should be evaluated rather than assumed.

## 4. Repurpose Agent Cards as Core Presets

Replace the old agent cards with lightweight, reusable core configurations.

A core preset describes how to access and configure a particular cognitive substrate. It does not define an independent personality or persistent identity.

Illustrative presets:

### Sol High

- Runtime: Codex
- Provider: OpenAI
- Model: GPT-6.2 Sol
- Authentication: OpenAI OAuth through the supported native runtime
- Reasoning effort: High
- Other inference parameters: Runtime defaults

### Inkling

- Runtime: Oh My Pi (OMP)
- Provider: Local inference
- Endpoint: Configured local endpoint
- Model: Inkling 2 Mini
- Temperature: Default
- Other inference parameters: Runtime defaults

### Astra High

- Runtime: Codex
- Provider: OpenAI
- Model: GPT-6.2 Astra
- Authentication: OpenAI OAuth through the supported native runtime
- Reasoning effort: High

These examples are illustrative. Use the actual model identifiers, runtime capabilities and authentication mechanisms supported by the installed integrations.

A core preset may contain:

- Stable configuration ID.
- Display name.
- Optional icon or avatar.
- Runtime.
- Provider.
- Model identifier.
- Endpoint, where applicable.
- Authentication or credential reference.
- Reasoning effort, where supported.
- Temperature, where supported.
- Other optional inference parameters.
- Capability metadata.
- Availability and health information.

Parameters should default to the native runtime's defaults unless explicitly overridden.

Only expose configuration options actually supported by the selected runtime and model.

Multiple presets may reference the same model with different configurations, such as Sol Medium, Sol High and Sol Extra High.

Do not retain obsolete personality sliders, artificial role hierarchies, agent credits, hiring and firing mechanics, retirement systems or conferences merely because the existing agent-card implementation supports them.

## 5. Independent Configuration Dimensions

Keep the following dimensions architecturally independent.

### Identity

The persistent identity anchor associated with the accumulated experience.

### Memory

The selected primary mycelium, permitted specialized mycelia, retrieval permissions and ingestion policy.

### Core

The selected model, runtime, endpoint and inference configuration.

### Environment

The current workspace, tools, execution permissions and application context.

Changing one dimension should not implicitly change the others.

In particular:

- Switching cores must not implicitly switch mycelia.
- Switching cores must not reset workspace permissions.
- Switching workspaces must not necessarily change identity.
- Switching mycelia must not silently transfer experiences between memory stores.
- Changing inference parameters must not create a new identity.

## 6. One-Click Core Switching

The user should be able to switch between configured cores with minimal friction.

The intended interaction is closer to selecting a different cognitive capability than selecting a different chatbot personality.

For example, the user might:

- Begin a conversation using ChatGPT.
- Switch to Inkling through OMP for local inference.
- Switch to Sol through Codex for implementation work.
- Switch to Astra for complex architectural reasoning.
- Return to Inkling for ordinary conversation.

The same identity and selected mycelium should remain available throughout, subject to the capabilities of the respective integrations.

Do not attempt to reproduce the native execution environments of ChatGPT, Codex or OMP.

Preserve their existing advantages, including native context management, compaction, tool execution and session handling.

## 7. Native Sessions and Cross-Runtime Continuity

Distinguish between:

- Continuing an existing native runtime session.
- Resuming a previously suspended native session.
- Importing an external conversation.
- Starting a new native session with Mycelium-supported continuity.
- Switching cores within a runtime that supports it.
- Switching between different runtimes.

Native session state may not be portable across runtimes.

Do not imply that a ChatGPT session can be transferred losslessly into Codex or OMP, or that Mycelium can be injected into an existing ChatGPT.com session where no supported mechanism exists.

Instead, Mycelium provides a common experience layer across these otherwise independent environments.

A conversation may originate outside Control Room, be imported later, and contribute to the selected mycelium.

The native memory systems of ChatGPT, Codex and OMP may continue operating independently. Mycelium does not need to replace them.

## 8. Core Provenance

Every captured experience should retain sufficient provenance to identify the cognitive and operational circumstances under which it occurred.

Where available, record:

- Originating runtime.
- Model identifier.
- Model version.
- Core preset ID and relevant configuration snapshot.
- Reasoning effort.
- Session and turn identifiers.
- Original interaction timestamp.
- Associated workspace.
- Attached mycelium.
- Relevant memory retrieval references.
- Whether the interaction was native, imported or continued from another environment.

Preserve this information through memory construction, sealing, retrieval and subsequent interpretation.

A newer or more capable core should be able to inspect experiences accumulated through older or smaller cores.

Core provenance provides useful context when interpreting an earlier conclusion, but must not be treated as an automatic truth or reliability ranking.

An experience remains authentic even if the originating core's reasoning was incorrect.

## 9. Memory Attachment and Session Boundaries

Investigate recording memory attachment epochs within sessions.

If the user switches mycelia during a conversation, the system should retain a record of which mycelium was attached during each portion of the interaction.

By default, asynchronous memory construction should use the attachment information recorded when the interaction occurred, not whichever mycelium happens to be active when the construction job executes.

Consider explicit user-controlled alternatives, including assigning an imported session to a chosen mycelium or deliberately transferring selected experiences.

Distinguish:

- Session continuity.
- Memory ownership.
- Memory retrieval access.
- Memory ingestion destinations.

These need not change together.

A core may eventually have one primary writable mycelium while accessing additional specialized mycelia for retrieval.

Be aware that changing the attached mycelium does not necessarily clear a runtime's existing context. Strict memory isolation may require a fresh native session.

Preserve separation between personal, specialized and experimental Lab mycelia.

## 10. Native Memory and Mycelium Coexistence

The core may receive information from both its native memory system and Mycelium.

Do not require the core to blindly prefer Mycelium.

Instead, investigate whether Mycelium can establish its usefulness through accessible provenance, verified experiences, successful retrievals and transparent revision histories.

When memory sources disagree, the core should be able to inspect the available evidence and distinguish between:

- Historical observations.
- Previous interpretations.
- Current accepted facts.
- Superseded conclusions.
- Unresolved contradictions.
- Unsupported recollections.

Mycelium should earn operational trust through demonstrated usefulness rather than through a mandatory declaration of authority.

The frozen core may reconstruct this trust during each initialization. As supporting experience becomes more accessible, the reconstruction may become progressively faster.

Corrections should preserve historical experience while allowing current facts and procedures to evolve.

Do not introduce a simplistic global rule that newer memories are necessarily more accurate than older memories.

## 11. Functional Task Assignments

Keep functional task assignments separate from core presets and persistent identity.

Allow the user to assign configured cores to tasks such as:

- General conversation.
- Agentic coding.
- Architectural reasoning.
- Memory construction.
- Semantic memory verification.
- Fact extraction and revision.
- Memory curation and dream-mode processing.
- Procedural memory evaluation.
- Background maintenance.

A single core may perform multiple functions.

Different cores may be assigned to different functions without requiring the creation of artificial personalities or an elaborate agent society.

Preserve deterministic, model-free operations wherever appropriate, particularly existing sealing and structural verification mechanisms.

Only involve a model when the operation genuinely requires intelligence.

## 12. Research Opportunities

The architecture should facilitate future investigation of functional identity and cognitive continuity across interchangeable cores.

Potential comparisons include:

A. Standard assistant initialization without Mycelium.

B. Detailed personality instructions without Mycelium.

C. Standard assistant initialization with Mycelium.

D. Minimal identity bootstrap with Mycelium.

Evaluate whether accumulated experience can provide greater behavioural continuity than explicitly prescribed personality.

Repeat across different cores, runtimes and inference configurations.

Distinguish characteristics attributable to the underlying model from characteristics reconstructed through accumulated experience.

Where possible, collect useful operational telemetry through ordinary use of Mycelium OS without contaminating personal memory with synthetic Lab experiments.

Formal experiments remain the responsibility of the separate Lab environment.

## 13. Implementation Direction

Astra should reconcile these requirements with the current architectural plan and actual implementation status.

Identify which changes are immediately necessary and which represent longer-term research objectives.

Delegate bounded implementation tasks to Sol with clear acceptance criteria.

Prioritize:

1. Simplified core presets.
2. Independent identity, memory, core and environment configuration.
3. Reliable core switching.
4. Native session handling.
5. Accurate interaction provenance.
6. Correct memory attachment and ingestion.
7. Functional task assignments.
8. Minimal identity bootstrap and progressive orientation.
9. Observability of continuity and memory usage.

Avoid introducing unnecessary abstractions or prematurely implementing speculative research mechanisms.

Do not rebuild functionality already provided by ChatGPT, Codex, OMP or the existing Mycelium machine.

Preserve the working native integrations.

## Guiding Principle

The core is interchangeable. The accumulated experience persists.

Mycelium OS should provide an environment in which an intelligence can operate through different cognitive substrates while maintaining access to its own history, acquired knowledge and learned procedures.

Identity is not necessarily something that must be authored in advance. It may emerge through accumulated experience.

The long-term aspiration is that calling Ninereeds does not require reconstructing a personality from instructions.

Ninereeds initializes, recalls, and continues.
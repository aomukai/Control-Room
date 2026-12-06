# One mind, interchangeable cores

The product decision on 3 December 2026 supersedes the multiple-store selector and identity reassignment proposed earlier. An installation starts one named personal AI with one writable memory store. The chosen name identifies both the conversational speaker and the interface. Control Room identifies the UI project, and Mycelium identifies the underlying memory technology. The user switches cognitive resources by selecting a core card. The workspace, file permissions and native execution environment remain independently controlled. The submitted [identity and cores brief](IDENTITY-AND-CORES.md) is preserved as the original research proposal.

## What the implementation establishes

| Question | Current answer |
| --- | --- |
| What persists across cards? | The named mind, its local transcript and sealed experiences. Core cards hold execution settings. The original interaction keeps a snapshot when a card is edited. |
| How does a new core orient itself? | In Oh My Pi Workbench chat, the entire system instruction is “You are {name}. Figure the rest out on your own.” The core decides when to search by words or inspect a memory ID. The host records receipts for results it supplied. The IDE retains the runtime’s coding instructions. |
| What happens to a session? | The host can reopen a compatible native thread or start a new one. Threads remain bound to the runtime, workspace, account, identity and relevant settings. Cross-runtime continuity comes from recalling experiences. |
| How does a cloud card obtain memory? | The user sees the destination when selecting the card. Temporary access is limited to that selection. A remembered decision is tied to the card and destination. A separate card has its own decision. |
| What happens to existing installations? | One-time setup can adopt a personal store in place. An archived store retains its original files. Its UI, reads, writes and background work are outside the chosen mind. A newly named mind can read adopted history even when a legacy native session has an incompatible binding. |
| What does provenance establish? | It records where and when an experience occurred, the card and execution details available from the runtime, and which memory receipts were returned. A sealed earlier conclusion can still be wrong. |
| Which tasks use cores? | Conversation, coding, memory writing and optional memory review use configurable core cards. A reviewer can share the writer’s model. Storage, sealing and structural checks continue through the deterministic storage dependency. |

For projectless Oh My Pi chat, the host opens a native SDK session with the selected model. The SDK provides streaming, history and compaction. It receives the chosen name and, when permitted, two read-only custom tools that call the turn’s memory service. The IDE launches the ordinary coding runtime in the granted workspace. The direct plan adapter offers read-only function tools. Native coding agents receive a turn-scoped memory service over MCP, with a local command available through the runtime’s skill system where needed. Each lookup checks the card’s permission and resolves receipts in the one active store. [Oh My Pi SDK](https://github.com/can1357/oh-my-pi/blob/v19.1.1/docs/sdk.md) · [MCP tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)

## Research in the Lab

Recognizing the same working relationship across models is a hypothesis. Moving a recorded decision from one core to another verifies access to evidence. It does not demonstrate that a behavioural identity has emerged.

A first Lab comparison can hold a prior decision, correction and task constant, then vary the model and its initialization. Compare a stock assistant, a personality prompt, memory access alone, and the minimal named bootstrap with memory access. Count turns and lookups until the core recovers the decision and its rationale. Record an incorrect recovery as a failure even when it is delivered confidently. Report actual latency and tokens where the runtime supplies them. Keep synthetic trials outside the personal memory store.

The personal app can derive attributed notes from new exchanges and optionally ask a second invocation to check each note against its source. This records the reviewer’s decision about what the conversation supports. Establishing whether a claim is true in the wider world, revising prior facts and evaluating a learned procedure remain separate research questions.

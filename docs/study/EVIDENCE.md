# Verification record

_Historical record: describes the original Java/Javalin Control Room (pinned revision a27e61b, Dec 2026), superseded by the personal implementation in `personal/`. Kept for provenance._

3 December 2026, Asia/Tokyo. The product decisions are in the [assessment](ASSESSMENT.md). This record distinguishes exercised behavior, code inspection and proposed acceptance tests.

## Control Room checkout, build and browser

| Check | Result |
|---|---|
| Source revision | Retrieved the requested GitHub repository into a disposable checkout. HEAD `a27e61bf73fe0bee6a7b5641d55428fbaa9d398c`, commit dated 10 February 2026, “Implement Pipeline Mode Phase A (tool execution end-to-end).” The audit checkout had no tracked modifications after build. [Pinned tree](https://github.com/aomukai/Control-Room/tree/a27e61bf73fe0bee6a7b5641d55428fbaa9d398c) |
| Build | OpenJDK 17.0.21.1, Gradle wrapper 8.5, temporary Gradle cache. `./gradlew --no-daemon test build` succeeded in 11 seconds. Compilation warned about unchecked operations; Gradle warned about deprecated features. Produced `build/libs/control-room-1.0.0-all.jar` and distributions. The first sandboxed attempt was prevented by Gradle's local socket; the successful run included compilation, test, packaging and check tasks. |
| Tests | JUnit XML reports 8 tests, 0 skipped, 0 failures, 0 errors in `com.miniide.tools.ToolCallParserTest`. The tests cover valid calls, unknown names/fields/argument keys, malformed or multiple JSON objects, function-like syntax and nonce mismatch. Browser scripts passed `node --check`. Manual scripts and installers were inventoried only. [JUnit class](https://github.com/aomukai/Control-Room/blob/a27e61bf73fe0bee6a7b5641d55428fbaa9d398c/src/test/java/com/miniide/tools/ToolCallParserTest.java) |
| Isolated start | Started the built JAR in a private Linux network/PID namespace with a disposable Java user home, work directory and workspace. No workstation home mount or external route. The launcher registered 22 controllers. Smoke probes and Firefox ran inside the namespace. The process stopped after the checks. |
| Successful requests | `GET /` 200 (34,207 bytes); `/api/tree` 200; `/api/dashboard/layout` 200; `/api/agents` 200, empty array in a fresh workspace. Fresh layout also empty. With no configured agent, a normal hello request returned the canned writing-assistant reply. These checks used no provider credential. |
| Fresh-history failure | `GET /api/versioning/status` returned 500, body `{"error":"NullPointerException"}`. The stack reached `Map.of` in `VersioningController.getStatus` at line 75. The empty-snapshot arm supplies a null last snapshot. [Source](https://github.com/aomukai/Control-Room/blob/a27e61bf73fe0bee6a7b5641d55428fbaa9d398c/src/main/java/com/miniide/controllers/VersioningController.java#L75) |
| Workspace switch | Saved a version-2 layout including a disposable Quick Notes item. GET returned its `workspaceId=audit-first`. Selected a newly created second workspace through its normal API. The server confirmed a live switch; the subsequent layout GET still returned `audit-first`. All state was disposable. The startup-bound layout store explains the result. [Layout store](https://github.com/aomukai/Control-Room/blob/a27e61bf73fe0bee6a7b5641d55428fbaa9d398c/src/main/java/com/miniide/DashboardLayoutStore.java#L18) |
| Listener and authentication | Inside the private namespace the socket was `*:18476` and Jetty logged `0.0.0.0:18476`. The application printed a localhost URL. Normal reads, layout save and workspace selection succeeded without application authentication. No external network exposure was needed for the test. |
| Visual inspection | Headless Firefox rendered the navigation rail, Files pane, welcome surface, console tabs and chat controls. The CDN was intentionally unreachable; no online Monaco typing, model-backed chat, full workbench interaction or cross-platform layout test is claimed. [Actual offline screenshot](control-room-offline.png) |

To reproduce the build, check out the pinned revision in a disposable location and run its wrapper under JDK 17 with a dedicated Gradle cache. For the startup checks, run the packaged JAR with a temporary `-Duser.home`, working directory, `--workspace` and `--port` inside a private network namespace. The reported wildcard bind makes that isolation material. An actual versioning recovery test should create a populated synthetic project; a successful HTTP root alone establishes little about editor behavior.

## Installed native runtime

| Check | Result |
|---|---|
| Binary | `/home/aomukai/.local/bin/codex` resolved to standalone release `0.173.0-x86_64-unknown-linux-musl/bin/codex`. `codex --version` returned 0.173.0. The separately listed global npm CLI package was 0.144.1. |
| Interfaces | Inspected `codex app-server --help`, `codex exec --help`, and ran `codex app-server generate-json-schema --out <temporary-directory>` without the experimental-fields option. Selected contracts included ClientRequest, ServerRequest, ServerNotification, ThreadStart/Read/Resume, ThreadTurnsList, TurnStart, ModelList, account flows, command/file approval and output, TurnDiffUpdated and FsWatch/FsChanged. |
| SDK availability | Current documentation describes the TypeScript and Python SDKs. The TypeScript package was unresolved from the audit checkout and did not appear in the global top-level list. The checked Python interpreter found no `openai_codex` module. No SDK installation or execution is claimed. [SDK guide](https://developers.openai.com/codex/sdk) |
| Initial app-server | Used a clean profile, private cwd and stdio. `initialize` → `initialized` → `model/list` (11 entries on that call) → `thread/start` with read-only sandbox/on-request approval → `thread/read` metadata succeeded. Reading turns before the first turn returned `-32601: list_turns is not supported yet` for both history calls. A new process could still resume the empty thread. |
| One completed turn | Used the actual binary with a synthetic HTTP/SSE Responses provider inside a private network namespace. It had a disposable profile and no account credentials. The provider emitted a fixed assistant message. The runtime produced turn-start, item-start/completion, assistant text delta and turn completion. After closing stdio and starting a new process on the same profile, `thread/resume` returned one turn. Both `thread/read` with turns and `thread/turns/list` succeeded on this populated thread. |
| Native approval | The fixture proposed the harmless command `pwd` with an approval requirement. The runtime emitted `item/commandExecution/requestApproval`; the client replied with the corresponding request ID and a decline decision. The runtime emitted the completed command item and continued to the fixture's final message. This exercised the approval round trip without granting permission. |
| Native file change and diff | The mocked model profiles advertised the command tool and omitted standalone patch. An unadvertised standalone patch yielded no file change. A normal patch submitted through the advertised command interface produced a native file-approval request. The harness accepted once. The real runtime created a disposable file and returned a completed file-change item with absolute path, add kind and the exact added text in the diff field. The disk content matched. No aggregate turn diff was observed before turn completion on this case. Browser-side dirty-buffer reconciliation remains untested. |
| Cancellation | With a delayed synthetic provider, the client sent `turn/interrupt` for the live turn ID. The runtime acknowledged it and emitted `turn/completed` with status interrupted. A new process resumed the thread, which contained one turn. |
| Outside these probes | No end-user OAuth/sign-in, subscription entitlement, charged inference, native sandbox escape testing, server crash during an edit, accepted destructive action, true model reasoning, or cross-client transcript completeness was exercised. The reconnect test restarted a process after a completed turn. The transport and fixture verify interface behavior at this version. |

Documentation was consulted on the audit date. The [official app-server guide](https://developers.openai.com/codex/app-server), [noninteractive guide](https://developers.openai.com/codex/noninteractive), [Codex auth guide](https://developers.openai.com/codex/auth) and [plan-usage preview](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) cover different surfaces. The installed binary labels app-server tooling experimental. Capability discovery and compatibility fixtures should accompany runtime upgrades.

## Live Trainbox evidence

Used the configured `ninereeds-trainbox` SSH alias and remote root `/home/aomukai/Ninereeds/Mycelium`. Reads included project-owned source, architecture documents, the wiki registry header, campaign MY-0537, finding MY-N0843, and the completed Campaign 380 direction review. The status command was `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pipeline.lab_history status`; its main entry opens `History(..., readonly=True)`. No queued work, scheduler setting, experiment, Lab control API or personal ingestion was invoked.

| Question | Primary live evidence |
|---|---|
| Where do faithfulness and mutable interpretation diverge? | `pipeline/lab_history.py` schema, train/read_cells, History.append/advance/episode/current/trace. Sealed payload cells and immutable revision records coexist with current head pointers. `docs/LAB_HISTORY_MYCELIUM.md` describes exact reviewed-result eligibility and backup scope. |
| Can verification be asynchronous? | `pipeline/lab_history_dream.py`, `lab_history_curation.py:147`, `lab_history_backup.py`, `pipeline/units/personal-mycelium-lab-history-*`. Separate checkpoints, idle checks, persistent batch progress, bounded retries and optional quote-checked notes. The Lab review filter and scientific filing priority are domain-specific. |
| What personal reader exists? | `mycelium/__main__.py`, `store.py`, `memory.py`, `retrieval.py`, `core.py`. Manual teach/search/recall/ask; explicit cluster, typed links and source attribution. Source text and learned-state storage have distinct roles. |
| What research mechanisms can inform a later contract? | `mycelium/pending_intake_journal_v2.py`, `navigation_links.py`, `belief_history_c314.py`, `versioned_procedure_c306.py`, `procedure_scope_c307.py`, `procedure_execution_c266.py`, `episode_search_refresh_c377.py`, `episode_correction_packing_c380.py`. Bounded capabilities and experimental contracts, not a shipped API suite. |
| What is actually operating? | Read-only status returned 1,756 questions, 201 established facts, 1,375 candidate heads, 723,375 cells, 26,965 links, 4,670 Lab thread messages and 243 dream notes. This is a point-in-time count for the Lab instance. It contains no ordinary Control Room interaction from this audit. |
| What constrains the roadmap? | `docs/PERSONAL_AI_MYCELIUM_DESIGN.md`, `docs/DESIGN_FEATURE_REGISTER.md`, `wiki/campaigns/MY-0537.md`, `wiki/findings/MY-N0843.md`, `reports/campaign-380-direction-review-20261203-v1.md`. Current staged reader remains unpublished, ingress disabled, workstation cues NO_SEND. Live publication requires verified physically independent backup. The Lab-history backup covers that separate Lab store. |
| What do the Lab routes mean? | `pipeline/runtime/mission_hub/api.py` registers Lab threads, chats, settings and research operations. These paths establish operational coupling. The research results above come from project findings/reports rather than inherited runtime configuration. |

Source fingerprints for readers checking against a later Trainbox state:

| Remote file | SHA-256 |
|---|---|
| `pipeline/lab_history.py` | `79c85699e59f2f6fecefd6119964ce2ac46bfbcafb4dc043d28bfc0a5c60fc8e` |
| `pipeline/lab_history_curation.py` | `82bf35c2629ce8809a5549e32d4241542b347d028e7b7f215f12c4f8e4aaaff7` |
| `pipeline/lab_history_backup.py` | `63b129305a76738432feea4eab165dbbc1dda4e11c48f79ca76e4574382eb9c2` |
| `mycelium/store.py` | `fe10b2bed08ac7a0fca1030b3ada39bf7d4673507da7d6a230a74c105684823c` |
| `mycelium/pending_intake_journal_v2.py` | `4f85826ea71c52ecd6f78e1954f69029af21af7c541c2704761193dbcc1a274c` |
| `mycelium/versioned_procedure_c306.py` | `f3a6409836bf0d40593a0b660a4fa65e9fa2928d2c0fe92ab40873e6540a9a36` |
| `reports/campaign-380-direction-review-20261203-v1.md` | `5ac6dacac2b909820dfb878c55f6f0b34968dd2d0e56ad16be373a5695bd3a66` |

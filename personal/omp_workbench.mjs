// ACP stdio adapter for workspace-free Oh My Pi SDK chats.
import { randomUUID } from "node:crypto";
import { mkdir, readdir } from "node:fs/promises";
import { join } from "node:path";
import { createInterface } from "node:readline";
import {
    createAgentSession, discoverAuthStorage, ModelRegistry, SessionManager, Settings,
} from "@oh-my-pi/pi-coding-agent";
import { Type } from "@oh-my-pi/omptype/typebox";

const cwd = process.cwd();
const profile = process.env.HOME;
const mind = process.env.CONTROL_ROOM_MIND_NAME;
const recallUrl = process.env.CONTROL_ROOM_RECALL_URL;
const provider = process.env.CONTROL_ROOM_OMP_PROVIDER;
const modelId = process.env.CONTROL_ROOM_OMP_MODEL;
const processing = process.env.CONTROL_ROOM_OMP_PROCESSING === "1";
const allowedRecall = !processing && /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}\/[\w-]{43}$/.test(recallUrl ?? "");

let session;
let manager;
let opening = false;
let activeTurn;
let cancelled = false;
let messageId;
let unsubscribe;
let auth;

class WorkbenchModelRegistry extends ModelRegistry {
    getAvailable(...args) {
        // Compaction and other SDK auxiliary requests can resolve from the
        // available catalog. Keep that catalog on the selected core.
        return super.getAvailable(...args).filter(model => model.provider === provider && model.id === modelId);
    }
}

function send(data) {
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", ...data }) + "\n");
}

function update(update) {
    send({ method: "session/update", params: { sessionId: manager.getSessionId(), update } });
}

function makeRecallTool(name, field, schema, description) {
    return {
        name,
        label: name === "recall" ? "Recall memory" : "Inspect memory",
        description,
        parameters: Type.Object({ [field]: schema }, { additionalProperties: false }),
        approval: "read",
        async execute(_id, args, _onUpdate, _context, signal) {
            try {
                const timeout = AbortSignal.timeout(8000);
                const response = await fetch(recallUrl, {
                    method: "POST",
                    headers: { "Content-Type": "application/json", Accept: "application/json" },
                    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
                    redirect: "error",
                    body: JSON.stringify({ jsonrpc: "2.0", id: randomUUID(), method: "tools/call",
                        params: { name, arguments: { [field]: args[field] } } }),
                });
                if (!response.ok) throw new Error();
                const body = await response.json();
                if (body.result?.isError || !Array.isArray(body.result?.content)) throw new Error();
                return { content: body.result.content, details: {} };
            } catch {
                throw new Error("The requested memory lookup was unavailable.");
            }
        },
    };
}

function stream(event) {
    if (event.type === "message_start" && event.message.role === "assistant") {
        messageId = randomUUID();
    } else if (event.type === "message_update" && event.assistantMessageEvent?.type === "text_delta") {
        const text = event.assistantMessageEvent.delta;
        if (!messageId) messageId = randomUUID();
        let offset = 0;
        while (offset < text.length) {
            let end = Math.min(offset + 8000, text.length);
            const last = text.charCodeAt(end - 1);
            if (end < text.length && last >= 0xD800 && last <= 0xDBFF) end++;
            update({ sessionUpdate: "agent_message_chunk", messageId,
                content: { type: "text", text: text.slice(offset, end) } });
            offset = end;
        }
    } else if (event.type === "tool_execution_start" || event.type === "tool_execution_end") {
        if (!["recall", "inspect_memory"].includes(event.toolName)) return;
        const start = event.type === "tool_execution_start";
        update({
            sessionUpdate: start ? "tool_call" : "tool_call_update",
            toolCallId: event.toolCallId,
            title: event.toolName === "recall" ? "Recall memory" : "Inspect memory",
            kind: "search",
            status: start ? "in_progress" : event.isError ? "failed" : "completed",
        });
    }
}

async function restoreHistory(rows, model) {
    if (!Array.isArray(rows)) return;
    const timestamp = Date.now();
    for (const [index, row] of rows.entries()) {
        if (!row || !["user", "assistant"].includes(row.role) || typeof row.text !== "string") {
            throw new Error("Invalid stored chat.");
        }
        const message = {
            role: row.role, timestamp: timestamp - rows.length + index,
            content: [{ type: "text", text: row.text }],
        };
        if (row.role === "assistant") {
            Object.assign(message, {
                api: model.api, provider: model.provider, model: model.id, stopReason: "stop",
                usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
                    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
            });
        }
        manager.appendMessage(message);
    }
    await manager.flush();
}

async function openSession(id, rows, system) {
    if (session || opening) throw new Error("A chat is already open.");
    if (!profile || !provider || !modelId ||
        (processing ? (id !== undefined || typeof system !== "string" || !system || system.length > 16000) :
            (!mind || /[\r\n]/.test(mind)))) {
        throw new Error("The Workbench model or mind is unavailable.");
    }
    opening = true;
    try {
        // A journal can contain recalled tool results and summaries. Keep it in a
        // separate directory so a turn without permission can never load it.
        const dir = join(profile, "workbench-sessions", allowedRecall ? "recall" : "plain");
        await mkdir(dir, { recursive: true, mode: 0o700 });
        if (id !== undefined) {
            if (typeof id !== "string" || !/^[a-zA-Z0-9-]{8,100}$/.test(id)) throw new Error();
            const matches = (await readdir(dir)).filter(name => name.endsWith(`_${id}.jsonl`));
            if (matches.length !== 1) throw new Error();
            manager = await SessionManager.open(join(dir, matches[0]), dir, undefined, { throwIfMissing: true });
            if (manager.getSessionId() !== id) throw new Error();
        } else {
            manager = SessionManager.create(cwd, dir);
        }

        const agentDir = join(profile, ".omp", "agent");
        const settings = await Settings.loadIsolated({ cwd, agentDir, overrides: { models: { offline: true } } });
        auth = await discoverAuthStorage(agentDir, { cwd, settings });
        const registry = new WorkbenchModelRegistry(auth, join(agentDir, "models.yml"), { settings });
        const model = registry.find(provider, modelId);
        if (!model) throw new Error("The selected Workbench model is unavailable.");
        if (id === undefined) {
            // Persist even a new empty journal so an interruption can be resumed.
            manager = await manager.persistCopy({ sessionDir: dir, suppressBreadcrumb: true });
            if (!processing) await restoreHistory(rows, model);
        }

        const customTools = allowedRecall ? [
            makeRecallTool("recall", "query", Type.String({ maxLength: 1024 }),
                "Search your memory by words, or use an empty query to explore recent experiences."),
            makeRecallTool("inspect_memory", "id", Type.String({ minLength: 1, maxLength: 128 }),
                "Read a specific memory and its origin by ID after finding it with recall."),
        ] : [];
        const allowedNames = customTools.map(tool => tool.name);
        const { session: opened } = await createAgentSession({
            cwd, agentDir, settings, model, modelRegistry: registry, sessionManager: manager,
            systemPrompt: processing ? system : `You are ${mind}.`,
            autoTitle: false, cacheWarming: "off", suppressAutoPrewalk: true,
            disableModelFallback: true, disableServerSideFallback: true,
            assertDispatchModel(selected) {
                if (selected.provider !== model.provider || selected.id !== model.id ||
                    selected.baseUrl !== model.baseUrl) throw new Error("The selected Workbench model changed.");
            },
            disableExtensionDiscovery: true, enableMCP: false,
            skills: [], contextFiles: [], promptTemplates: [], slashCommands: [], additionalDirectories: [],
            restrictToolNames: true, allowRestrictedCustomTools: true, toolNames: allowedNames, customTools,
        });
        session = opened;
        if (session.model?.provider !== model.provider || session.model.id !== model.id) {
            throw new Error("The selected Workbench model is unavailable.");
        }
        const activeNames = session.getActiveToolNames();
        if (activeNames.some(name => !allowedNames.includes(name)) ||
            allowedNames.some(name => !activeNames.includes(name))) {
            throw new Error("The Workbench tool configuration is unavailable.");
        }
        unsubscribe = session.subscribe(stream);
        return { sessionId: manager.getSessionId(), models: { currentModelId: session.model.id } };
    } finally {
        opening = false;
    }
}

async function prompt(params) {
    const blocks = params.prompt;
    const first = Array.isArray(blocks) ? blocks[0] : undefined;
    if (!Array.isArray(blocks) || first?.type !== "text" || typeof first.text !== "string" || activeTurn) {
        throw new Error();
    }
    const images = [];
    for (const block of blocks.slice(1)) {
        if (block?.type !== "image" || typeof block.data !== "string" || typeof block.mimeType !== "string") {
            throw new Error();
        }
        images.push({ type: "image", data: block.data, mimeType: block.mimeType });
    }
    cancelled = false;
    messageId = undefined;
    const text = first.text;
    activeTurn = (async () => {
        try {
            await session.prompt(text, { images, expandPromptTemplates: false, synthetic: true,
                userInitiated: true, attribution: "user", throwOnDrop: true });
            if (cancelled) return { stopReason: "cancelled" };
            const last = session.getLastAssistantMessage();
            switch (last?.stopReason) {
                case "length": return { stopReason: "max_tokens" };
                case "aborted": return { stopReason: "cancelled" };
                case "stop": return { stopReason: "end_turn" };
                default: throw new Error();
            }
        } finally {
            await manager.flush();
        }
    })();
    try {
        return await activeTurn;
    } catch {
        if (cancelled) return { stopReason: "cancelled" };
        throw new Error();
    } finally {
        activeTurn = undefined;
    }
}

async function dispatch({ id, method, params = {} }) {
    try {
        let result;
        if (method === "initialize") {
            result = { protocolVersion: 1, agentCapabilities: { loadSession: true } };
        } else if (method === "session/new" || method === "session/load") {
            result = await openSession(method === "session/load" ? params.sessionId ?? null : undefined,
                params._meta?.controlRoomHistory, params._meta?.systemPrompt);
        } else if (session && params.sessionId === manager.getSessionId() && method === "session/prompt") {
            result = await prompt(params);
        } else if (session && params.sessionId === manager.getSessionId() && method === "session/cancel") {
            if (activeTurn) {
                cancelled = true;
                await session.abort();
            }
            result = {};
        } else {
            if (id !== undefined) send({ id, error: { code: -32601, message: "Method unavailable." } });
            return;
        }
        if (id !== undefined) send({ id, result });
    } catch {
        if (id !== undefined) send({ id, error: { code: -32000, message: "Oh My Pi could not complete the request." } });
    }
}

const input = createInterface({ input: process.stdin, terminal: false });
for await (const line of input) {
    try {
        const message = JSON.parse(line);
        if (message?.jsonrpc === "2.0") void dispatch(message);
    } catch {
        send({ id: null, error: { code: -32700, message: "Invalid JSON." } });
    }
}
if (activeTurn) {
    cancelled = true;
    await session?.abort();
    await activeTurn.catch(() => {});
}
unsubscribe?.();
await session?.dispose();
await auth?.close();

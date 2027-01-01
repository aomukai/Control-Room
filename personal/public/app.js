"use strict";

const element = (id) => document.getElementById(id);
const draftFields = ["memory-text", "recall-query", "question"];
const drafts = new Map();
const dateFormat = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});
let legacyStores = [];
let activeView;
let creating = false;
let mode = "chat-workbench";
let workbenchAgent = "codex";
let workbenchPane = "chat";
try {
  if (sessionStorage.getItem("control-room.workbench-pane") === "chat") workbenchPane = "chat";
} catch {
  // Default to the native agent chat when session storage is unavailable.
}

async function request(path, { body, signal, method = body ? "POST" : "GET" } = {}) {
  const response = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal,
    cache: "no-store",
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const detail = data?.error || `Request failed (HTTP ${response.status}).`;
    const error = new Error(detail.replace(/\bmycelium\b/gi, "mind").replace(/\bmycelia\b/gi, "minds"));
    error.serverMessage = detail;
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

function show(id, text = "") {
  element(id).textContent = text;
}

function selectMycelium(mycelium) {
  if (activeView?.id === mycelium.id) return;
  activeView?.controller.abort();
  const view = {
    id: mycelium.id,
    name: mycelium.name,
    identity: mycelium.identity || null,
    readOnly: Boolean(mycelium.readOnly),
    base: `/api/mycelia/${encodeURIComponent(mycelium.id)}`,
    controller: new AbortController(),
    searchNumber: 0,
    appliedQuery: "",
  };
  activeView = view;

  const draft = drafts.get(view.id) || {};
  for (const id of draftFields) element(id).value = draft[id] || "";
  for (const id of ["remember-status", "remember-error", "ask-error"]) show(id);
  element("remember-button").disabled = false;
  element("memory-text").readOnly = false;

  showMindName(view);

  applyWidgets();
  renderMode();
  window.setConversationMycelium?.(mycelium);
  document.dispatchEvent(new CustomEvent("mycelium-change", { detail: mycelium }));
  recall(view, draft.appliedQuery || "");
}

function mindDisplayName(view = activeView) {
  return view?.identity?.name || view?.name || "";
}

function showMindName(view) {
  const name = mindDisplayName(view);
  document.title = name;
  show("scope-title", name);
  show("mind-brand", name);
  element("mind-titlebar").hidden = false;
  element("mind-setup-heading").hidden = true;
  element("mind-settings").setAttribute("aria-label", `${name} settings`);
  element("mind-views").setAttribute("aria-label", `${name} views`);
}

function recordedSpeaker(provenance) {
  const name = provenance?.identity?.name;
  return provenance?.origin !== "chatgpt-import" && typeof name === "string" && name.trim() ? name : "";
}

function renderMindSetup() {
  element("start-mind-content").hidden = Boolean(activeView);
  element("start-ai-form").hidden = Boolean(activeView);
  const select = element("mind-legacy-store");
  element("mind-migration").hidden = !legacyStores.length;
  select.required = Boolean(legacyStores.length);
  select.replaceChildren();
  if (!legacyStores.length) return;
  const options = [
    ["", "Choose starting memory"], ["empty", "Start with empty memory"],
    ...legacyStores.map(({ id, name, identity, available, error }) =>
      [id, [name, identity?.id || id, error].filter(Boolean).join(" · "), available === false]),
  ];
  for (const [value, name, unavailable] of options) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = name;
    option.disabled = !value || Boolean(unavailable);
    select.append(option);
  }
  select.value = "";
}

async function loadLibrary() {
  show("library-status", "Loading…");
  show("library-error");
  element("retry-library").hidden = true;
  try {
    const { mind, existing } = await request("/api/personal-ai");
    legacyStores = existing || [];
    if (mind) selectMycelium(mind);
    renderMindSetup();
    window.storageOnboarding?.(mind);
    show("library-status");
  } catch (error) {
    show("library-status");
    show("library-error", error.message);
    element("retry-library").hidden = false;
  }
}

function renderMemories(id, memories, view) {
  const items = memories.map((memory) => {
    const item = document.createElement("li");
    const text = document.createElement("p");
    text.className = "memory-text";
    text.textContent = memory.text;
    item.append(text);

    const date = new Date(memory.createdAt);
    if (memory.createdAt && Number.isFinite(date.getTime())) {
      const timestamp = document.createElement("time");
      timestamp.dateTime = date.toISOString();
      timestamp.textContent = dateFormat.format(date);
      item.append(timestamp);
    }
    if (view && memory.id) item.append(memoryInspector(view, memory.id));
    return item;
  });
  element(id).replaceChildren(...items);
}

function provenanceDetails(provenance) {
  if (!provenance || typeof provenance !== "object") return null;
  const identity = provenance.identity;
  const workspace = provenance.workspace;
  const derived = provenance.derivedMemory;
  const describe = (value) => typeof value === "string" ? value : value?.name || value?.id;
  const processingCore = (card) => [describe(card), card?.model, card?.effort].filter(Boolean).join(" · ");
  const fields = [
    ["Mind", describe(identity)],
    ["Origin", describe(provenance.origin)],
    ["Mind ID", provenance.scopeId],
    ["Core card", describe(provenance.corePreset) || describe(provenance.preset) || provenance.presetId],
    ["Core", describe(provenance.core)],
    ["Core seal", provenance.coreSealed === true ? "Sealed at capture"
      : provenance.coreSealed === false ? "Unsealed at capture — the card may have changed since" : ""],
    ["Runtime", describe(provenance.runtime)],
    ["Provider", describe(provenance.provider)],
    ["Model", describe(provenance.model)],
    ["Configured reasoning effort", provenance.configuredEffort || provenance.corePreset?.effort || (provenance.corePreset ? "Runtime default" : "")],
    ["Transmitted effort", provenance.transmittedEffort],
    ["Provider-reported effort", provenance.acknowledgedEffort],
    ["Effective effort", provenance.effectiveEffort],
    ["Runtime effort", provenance.acknowledgedEffort || provenance.configuredEffort ? "" : provenance.effort],
    ["Workspace", describe(workspace)],
    ["Retrieved memories", Array.isArray(provenance.retrievalIds) ? provenance.retrievalIds.join("\n") : ""],
    ["Session", provenance.sessionId],
    ["Turn", provenance.turnId],
    ["Started", provenance.startedAt],
    ["Completed", provenance.completedAt],
  ];
  if (derived && typeof derived === "object") {
    fields.unshift(
      ["Source speaker", derived.sourceRole === "user" ? "User" : derived.sourceRole === "assistant" ? "Assistant" : ""],
      ["Memory writer", processingCore(derived.cores?.writer)],
      ["Review", derived.reviewed ? "Checked against the source exchange" : "Review skipped"],
      ["Memory reviewer", processingCore(derived.cores?.reviewer)],
      ["Processed", derived.processedAt],
      ["Source conversation", provenance.conversationId],
    );
  }
  const rows = document.createElement("dl");
  for (const [name, value] of fields) {
    if (!value) continue;
    const term = document.createElement("dt");
    const detail = document.createElement("dd");
    term.textContent = name;
    detail.textContent = value;
    rows.append(term, detail);
  }
  if (!rows.childElementCount) return null;
  const details = document.createElement("details");
  details.className = "provenance-details";
  const summary = document.createElement("summary");
  summary.textContent = "Provenance";
  details.append(summary, rows);
  const source = derived && sourceExchangeDetails(activeView, provenance);
  if (source) details.append(source);
  return details;
}

function sourceExchangeDetails(view, provenance) {
  const { scopeId, conversationId, turnId } = provenance;
  const validId = (id) => typeof id === "string" && /^[a-f0-9]{32}$/.test(id);
  if (!view || scopeId !== view.id || !validId(conversationId) || !validId(turnId)) return null;
  const details = document.createElement("details");
  const title = document.createElement("summary");
  const content = document.createElement("div");
  title.textContent = "Source exchange";
  details.append(title, content);
  let ready = false;
  let loading = false;
  details.addEventListener("toggle", async () => {
    if (!details.open || ready || loading || view !== activeView) return;
    content.textContent = "Loading source exchange…";
    loading = true;
    try {
      const chat = await request(`${view.base}/conversations/${encodeURIComponent(conversationId)}`, {
        signal: view.controller.signal,
      });
      if (view !== activeView || !details.isConnected) return;
      const turn = chat.turns.find(({ id }) => id === turnId);
      if (!turn) {
        content.textContent = "The source exchange is unavailable.";
        return;
      }
      content.replaceChildren();
      for (const [speaker, text] of [["User", turn.question],
        [recordedSpeaker(turn.provenance) || turn.core || "Assistant", turn.answer]]) {
        if (!text) continue;
        const heading = document.createElement("strong");
        heading.textContent = speaker;
        const message = document.createElement("p");
        message.className = "memory-text";
        message.textContent = text;
        content.append(heading, message);
      }
      ready = true;
    } catch (error) {
      if (view === activeView && details.isConnected) content.textContent = error.message;
    } finally {
      loading = false;
    }
  });
  return details;
}

function memoryInspector(view, id, { includeText = false } = {}) {
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  const content = document.createElement("div");
  summary.textContent = "Inspect memory";
  details.className = "memory-inspector";
  details.append(summary, content);
  let loading = false;
  let loaded = false;
  details.addEventListener("toggle", async () => {
    if (!details.open || loaded || loading || activeView !== view) return;
    loading = true;
    content.textContent = "Loading memory details…";
    try {
      const memory = await request(`${view.base}/memories/${encodeURIComponent(id)}`, {
        signal: view.controller.signal,
      });
      if (activeView !== view || !details.isConnected) return;
      const rows = document.createElement("dl");
      const fields = [
        ["Source", memory.source],
        ["Event time", memory.eventTime],
        ["Cells", memory.cells.map((cell) => `${cell.id} · ${cell.bytes} bytes`).join("\n")],
        ["Links", memory.links.map((link) => `${link.source} → ${link.target} · ${link.relation}`).join("\n")],
      ];
      if (includeText) fields.unshift(["Memory", memory.text]);
      for (const [label, value] of fields) {
        const key = document.createElement("dt");
        const row = document.createElement("dd");
        key.textContent = label;
        row.textContent = value || "None";
        rows.append(key, row);
      }
      content.replaceChildren(rows);
      const provenance = provenanceDetails(memory.provenance);
      if (provenance) content.append(provenance);
      loaded = true;
    } catch (error) {
      if (activeView === view) content.textContent = error.message;
    } finally {
      loading = false;
    }
  });
  return details;
}

function setDraft(id, field, value) {
  if (!drafts.has(id)) drafts.set(id, {});
  drafts.get(id)[field] = value;
}

async function recall(view, query) {
  const searchNumber = ++view.searchNumber;
  const isCurrent = () => activeView === view && view.searchNumber === searchNumber;
  view.appliedQuery = query;
  setDraft(view.id, "appliedQuery", query);
  show("recall-error");
  show("recall-status", "Loading memories…");
  renderMemories("recall-memories", []);
  try {
    const { memories } = await request(`${view.base}/memories?q=${encodeURIComponent(query)}`, {
      signal: view.controller.signal,
    });
    if (!isCurrent()) return;
    renderMemories("recall-memories", memories, view);
    if (memories.length) {
      const count = `${memories.length} ${memories.length === 1 ? "memory" : "memories"}`;
      show("recall-status", query ? `${count} matching “${query}”.` : `Showing ${count}.`);
    } else {
      show("recall-status", query ? `No memories matching “${query}”.` : "No memories saved here yet.");
    }
  } catch (error) {
    if (!isCurrent()) return;
    show("recall-status");
    show("recall-error", error.message);
  }
}

for (const id of draftFields) {
  element(id).addEventListener("input", (event) => {
    if (activeView) setDraft(activeView.id, id, event.target.value);
  });
}

element("retry-library").addEventListener("click", loadLibrary);

element("start-ai-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (creating || activeView) return;
  const input = element("personal-ai-name");
  const button = element("start-ai-button");
  const select = element("mind-legacy-store");
  const name = input.value.trim();
  const setupCore = element("setup-conversation-core");
  const setupWriter = element("setup-memory-writer");
  const coreChoice = setupCore.value;
  const wantsWriter = setupWriter.checked;
  if (!name) {
    show("start-ai-error", "Enter a name.");
    input.focus();
    return;
  }
  if (legacyStores.length && !select.value) {
    show("start-ai-error", "Choose starting memory.");
    select.focus();
    return;
  }
  const adoption = legacyStores.find(store => store.id === select.value);
  if (adoption && !window.confirm([
    `Use ${adoption.name} as the starting mind?`, adoption.path,
    `Scope ${adoption.id}`, adoption.identity ? `Preserve identity ${adoption.identity.id}`
      : `Register a first identity named ${name} for this legacy store.`
  ].join("\n"))) return;
  creating = true;
  input.readOnly = true;
  select.disabled = true;
  setupCore.disabled = true;
  setupWriter.disabled = true;
  button.disabled = true;
  button.textContent = "Starting…";
  show("start-ai-error");
  try {
    const mind = await request("/api/personal-ai", {
      body: { name, sourceId: legacyStores.length ? (select.value === "empty" ? null : select.value) : undefined },
    });
    input.value = "";
    selectMycelium(mind);
    renderMindSetup();
    if (!legacyStores.length) {
      try { localStorage.setItem("control-room.storage-notice.v1", "shown"); } catch { /* optional */ }
    }
    try {
      const core = await window.configureSetupCore(coreChoice);
      if (wantsWriter && core) {
        try {
          await window.configureSetupMemory(activeView);
        } catch (error) {
          // Memory consent is informational: surface the problem but keep going.
          show("mind-setup-warning", `Your mind is ready. Memory setup needs attention in Settings. ${error.message}`);
        }
      }
    } catch (error) {
      show("mind-setup-warning", `Your mind is ready. Finish setup in Settings. ${error.message}`);
      setMode("settings-view");
      return;
    }
    setMode("chat-workbench");
  } catch (error) {
    show("start-ai-error", error.message);
    input.focus();
    if (error.status === 409) loadLibrary();
  } finally {
    creating = false;
    input.readOnly = false;
    select.disabled = false;
    setupCore.disabled = false;
    setupWriter.disabled = !setupCore.value || setupCore.value === "later";
    button.disabled = false;
    button.textContent = "Start";
  }
});

element("recall-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (activeView) recall(activeView, element("recall-query").value.trim());
});

element("clear-search").addEventListener("click", () => {
  if (!activeView) return;
  element("recall-query").value = "";
  setDraft(activeView.id, "recall-query", "");
  recall(activeView, "");
  element("recall-query").focus();
});

element("remember-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const view = activeView;
  const button = element("remember-button");
  if (!view || view.readOnly || button.disabled) return;
  const input = element("memory-text");
  const text = input.value;
  if (!text.trim()) {
    show("remember-error", "Enter memory text.");
    input.focus();
    return;
  }
  button.disabled = true;
  input.readOnly = true;
  show("remember-error");
  show("remember-status", "Saving memory…");
  try {
    await request(`${view.base}/memories`, { body: { text } });
    if (activeView !== view) return;
    input.value = "";
    setDraft(view.id, "memory-text", "");
    show("remember-status", "Memory saved.");
    recall(view, view.appliedQuery);
  } catch (error) {
    if (activeView !== view) return;
    show("remember-status");
    show("remember-error", error.message);
  } finally {
    if (activeView === view) {
      button.disabled = false;
      input.readOnly = false;
    }
  }
});

element("ask-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!activeView || activeView.readOnly) return;
  const question = element("question").value;
  if (!question.trim()) {
    show("ask-error", "Enter a question.");
    element("question").focus();
    return;
  }
  workbenchAgent = "codex";
  setMode("chat-workbench");
  const personal = window.personalDashboard?.isPersonal();
  if (!personal) window.openCardChat?.();
  const composer = element(personal ? "simple-chat-question" : "native-question");
  if (!personal && !element("native-runtime").value) {
    show("native-error", "Your question is still in Memory. Choose an available CLI runtime first.");
    return;
  }
  if (composer.readOnly || composer.value.trim()) {
    show(personal ? "simple-chat-error" : "native-error", "Your question is still in Memory. Finish or clear the current chat draft first.");
    composer.focus();
    return;
  }
  composer.value = question;
  composer.dispatchEvent(new Event("input", { bubbles: true }));
  composer.focus();
});

const modeButtons = Array.from(document.querySelectorAll("[data-mode]"));

function renderMode() {
  const started = Boolean(activeView);
  document.body.dataset.hasMind = String(started);
  for (const button of modeButtons) {
    const selected = button.dataset.mode === mode;
    button.setAttribute("aria-pressed", String(selected));
    button.classList.toggle("is-active", selected);
    const panel = element(button.dataset.mode);
    panel.hidden = !started || !selected;
    panel.classList.toggle("active", started && selected);
  }
  syncMemoryButton();
  const ide = mode === "files-view";
  const filesView = element("files-view");
  filesView.hidden = !started || !ide;
  filesView.classList.toggle("active", started && ide);
  element("workspace-picker").hidden = !ide;
  element("explorer-panel").hidden = !started || !ide;
  element("explorer-resize").hidden = !started || !ide;
  element("left-sidebar").hidden = !started;
  // The agent chat is no longer embedded in the workbench: it lives in the IDE
  // (workspace mode) and, on the workbench, only inside the floating card chat.
  if (cardChatOpen && (ide || !started)) closeCardChat();
  if (ide) {
    const chat = element("native-view");
    const slot = element("ide-native-slot");
    if (chat.parentElement !== slot) slot.append(chat);
    chat.hidden = false;
    const activity = element("native-activity-widget");
    const activitySlot = element("ide-activity-slot");
    if (activity.parentElement !== activitySlot) activitySlot.append(activity);
    activity.open = true;
    show("native-heading", "Agent chat");
  } else if (started) {
    // Keep the agent-activity widget inside the (parked) native chat so it rides
    // along into the floating panel when a card is opened.
    const activity = element("native-activity-widget");
    const activitySlot = element("workbench-activity-slot");
    if (activity && activitySlot && activity.parentElement !== activitySlot) activitySlot.append(activity);
  }
}

const PANE_SIZE_KEY = "control-room.pane-sizes";

function readPaneSizes() {
  try {
    const stored = JSON.parse(localStorage.getItem(PANE_SIZE_KEY) || "{}");
    return stored && typeof stored === "object" ? stored : {};
  } catch {
    return {};
  }
}

function writePaneSize(property, value) {
  try {
    const sizes = readPaneSizes();
    sizes[property] = value;
    localStorage.setItem(PANE_SIZE_KEY, JSON.stringify(sizes));
  } catch {
    // Panel sizes are a convenience; ignore storage failures.
  }
}

function bindPaneResize(handleId, paneId, property, direction, options = {}) {
  const handle = element(handleId);
  const pane = element(paneId);
  const root = document.documentElement;
  const axis = options.axis === "y" ? "y" : "x";
  const min = options.min ?? 160;
  const max = options.max ?? (() => Math.min(530, Math.floor(window.innerWidth * .48)));
  const sizeOf = () => Math.round(axis === "x"
    ? pane.getBoundingClientRect().width
    : pane.getBoundingClientRect().height);
  const apply = (size, persist = true) => {
    const cap = Math.max(min, max());
    const next = Math.min(cap, Math.max(min, Math.round(size)));
    root.style.setProperty(property, `${next}px`);
    handle.setAttribute("aria-valuenow", next);
    handle.setAttribute("aria-valuemax", cap);
    if (axis === "x") window.refreshEditorLayout?.();
    if (persist) writePaneSize(property, next);
  };
  handle.setAttribute("aria-valuemin", min);
  handle.setAttribute("aria-valuemax", Math.max(min, max()));
  handle.setAttribute("aria-valuenow", sizeOf() || (paneId === "chat-panel" ? 320 : 260));
  handle.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const origin = axis === "x" ? event.clientX : event.clientY;
    const size = sizeOf();
    handle.setPointerCapture(event.pointerId);
    handle.onpointermove = (move) => {
      const delta = (axis === "x" ? move.clientX : move.clientY) - origin;
      apply(size + delta * direction);
    };
    handle.onlostpointercapture = () => { handle.onpointermove = null; };
    event.preventDefault();
  });
  handle.addEventListener("keydown", (event) => {
    const keys = axis === "x" ? ["ArrowLeft", "ArrowRight"] : ["ArrowUp", "ArrowDown"];
    if (!keys.includes(event.key)) return;
    const grow = event.key === "ArrowRight" || event.key === "ArrowDown";
    apply(sizeOf() + (grow ? 16 : -16) * direction);
    event.preventDefault();
  });
  const saved = readPaneSizes()[property];
  if (Number.isFinite(saved)) apply(saved, false);
  return apply;
}

// Explorer/files can be dragged fully left to collapse to zero width.
bindPaneResize("explorer-resize", "explorer-panel", "--explorer-pane-width", 1, { min: 0 });
// Agent chat can be dragged all the way left until the editor/files collapse.
bindPaneResize("chat-resize", "chat-panel", "--agent-pane-width", -1, {
  max: () => {
    const split = element("main-split");
    const width = split && split.clientWidth ? split.clientWidth : window.innerWidth;
    return Math.max(160, width - 8);
  },
});
// Bottom console height (drag its top edge up/down).
bindPaneResize("console-resize", "bottom-console", "--console-height", -1, {
  axis: "y",
  min: 80,
  max: () => Math.floor(window.innerHeight * 0.85),
});

// The Memories surface moved into Settings, so the remember/recall widgets are
// reachable only while that panel is the visible one.
function memorySurfaceActive() {
  return mode === "settings-view" && window.settingsCategory?.() === "storage"
    && window.storagePanelActive?.("memories") === true;
}
window.memorySurfaceActive = memorySurfaceActive;

let settingsReturn = null;

function setMode(nextMode) {
  if (nextMode === "settings-view" && mode !== "settings-view") {
    settingsReturn = { mode, opener: document.activeElement };
  }
  mode = nextMode;
  renderMode();
  document.dispatchEvent(new CustomEvent("mode-change"));
}

function syncMemoryButton() {
  const settings = element("btn-open-settings");
  const on = mode === "settings-view";
  settings.setAttribute("aria-pressed", String(on));
  settings.classList.toggle("is-active", on);
}

document.addEventListener("storage-panel-change", ({ detail }) => {
  syncMemoryButton();
  if (detail.name === "memories" && activeView) recall(activeView, activeView.appliedQuery);
});

// The Memories panel lives in the Storage category, so entering that category
// changes which sidebar button is active and may reveal a fresh panel.
document.addEventListener("settings-category-change", ({ detail }) => {
  syncMemoryButton();
  if (detail.name === "storage" && window.storagePanelActive?.("memories") === true && activeView) {
    recall(activeView, activeView.appliedQuery);
  }
});

function showIdeConsole(name) {
  for (const button of document.querySelectorAll("[data-console]")) {
    const selected = button.dataset.console === name;
    button.classList.toggle("active", selected);
    button.setAttribute("aria-pressed", String(selected));
    element(`${button.dataset.console}-panel`).classList.toggle("active", selected);
  }
  requestAnimationFrame(() => window.refreshEditorLayout?.());
}

for (const button of document.querySelectorAll("[data-console]")) {
  button.addEventListener("click", () => showIdeConsole(button.dataset.console));
}
element("btn-sidebar-search").addEventListener("click", () => {
  setMode("files-view");
  showIdeConsole("search");
  element("file-query").focus();
});
element("btn-new-file").addEventListener("click", () => {
  const form = element("file-create");
  if (!element("workspace-select").value) {
    element("workspace-select").focus();
    return;
  }
  form.hidden = !form.hidden;
  if (!form.hidden) element("file-path").focus();
});

function setWorkbenchPane(pane) {
  workbenchPane = pane;
  try {
    sessionStorage.setItem("control-room.workbench-pane", pane);
    if (pane === "chat") sessionStorage.setItem("control-room.workbench-chat", workbenchAgent);
  } catch {
    // Retain the selected pane for the current page.
  }
  renderMode();
}

document.addEventListener("core-preset-change", ({ detail }) => {
  if (detail.preset && ["direct", "chat-workbench"].includes(detail.surface)) setWorkbenchPane("chat");
});

// ---- Floating card chat (workbench) ---------------------------------------
// Reuses the single native agent-chat component (#native-view). Left-clicking a
// card on the workbench opens it as a floating overlay bound to that card's core
// via the same activeCorePreset("chat-workbench") path the IDE chat uses. The
// native chat keys state per card (preset), so each card keeps and resumes its
// own session; click-outside only hides the panel — it never clears a session.
let cardChatOpen = false;

// Per-card "last conversation" pointer, so reopening a card (even after a full
// page reload, when the native component's own sessionStorage pointer is gone)
// auto-resumes that card's most recent conversation. The conversations themselves
// are stored durably by the server; this only remembers which one to reselect.
const CARD_CHAT_STORE = "control-room.card-chat-last";
function readCardChatStore() {
  try { return JSON.parse(localStorage.getItem(CARD_CHAT_STORE) || "{}") || {}; } catch { return {}; }
}
function writeCardChatStore(map) {
  try { localStorage.setItem(CARD_CHAT_STORE, JSON.stringify(map)); } catch { /* memory only */ }
}
function floatingCardId() {
  return window.activeCorePreset?.("chat-workbench")?.id || null;
}
function saveFloatingCardChat() {
  const panel = element("card-chat-panel");
  if (!panel || panel.hidden) return;
  const cardId = floatingCardId();
  if (!cardId) return;
  const cid = element("native-conversations")?.value || "";
  const map = readCardChatStore();
  if (cid) map[cardId] = cid; else delete map[cardId];
  writeCardChatStore(map);
}
// After the native chat rebinds to a card, wait for its history list to load and
// select the remembered conversation for that card.
function restoreFloatingCardChat(cardId) {
  const target = readCardChatStore()[cardId];
  if (!target) return;
  let tries = 0;
  const tick = () => {
    if (!cardChatOpen || floatingCardId() !== cardId) return;
    const sel = element("native-conversations");
    if (!sel) return;
    if (sel.value === target) return;
    if ([...sel.options].some((option) => option.value === target)) {
      sel.value = target;
      sel.dispatchEvent(new Event("change", { bubbles: true }));
      return;
    }
    if (++tries < 40) setTimeout(tick, 120);
  };
  tick();
}

function cardIsSimpleChat(preset) {
  // Provider cards chat without running a CLI; harness-only cards use native chat.
  return Boolean(preset && (preset.endpoint || preset.provider === "chatgpt-plan"));
}

function openCardChat(preset) {
  if (window.personalDashboard?.isPersonal()) return;
  const panel = element("card-chat-panel");
  if (!panel) return;
  const card = preset || window.activeCorePreset?.("chat-workbench") || null;
  if (cardIsSimpleChat(card) && window.openSimpleChat) {
    const chat = element("native-view");
    if (chat) chat.hidden = true;
    panel.hidden = false;
    cardChatOpen = true;
    window.openSimpleChat(card);
    return;
  }
  // Native/CLI path: reuse the single agent-chat component bound to the card.
  if (window.closeSimpleChat) window.closeSimpleChat();
  const chat = element("native-view");
  const mount = element("card-chat-mount");
  if (chat && mount && chat.parentElement !== mount) mount.appendChild(chat);
  if (chat) chat.hidden = false;
  panel.hidden = false;
  cardChatOpen = true;
  const composer = element("native-question");
  if (composer && !composer.readOnly) composer.focus();
  const cardId = card?.id || floatingCardId();
  if (cardId) restoreFloatingCardChat(cardId);
}
window.openCardChat = openCardChat;

function closeCardChat() {
  const panel = element("card-chat-panel");
  if (!panel) return;
  saveFloatingCardChat();
  if (window.closeSimpleChat) window.closeSimpleChat();
  panel.hidden = true;
  cardChatOpen = false;
}
window.closeCardChat = closeCardChat;

element("card-chat-close")?.addEventListener("click", () => closeCardChat());
element("native-conversations")?.addEventListener("change", () => saveFloatingCardChat());
window.addEventListener("beforeunload", () => saveFloatingCardChat());

// Click outside hides the panel without ending the session. Clicks on a card
// (inside #agent-list) and inside modal dialogs are excluded so switching cards
// and opening a dialog do not dismiss it.
document.addEventListener("mousedown", (event) => {
  if (!cardChatOpen) return;
  const panel = element("card-chat-panel");
  if (!panel || panel.hidden) return;
  const target = event.target;
  if (panel.contains(target)) return;
  if (element("agent-list")?.contains(target)) return;
  if (target.closest?.("dialog")) return;
  closeCardChat();
});

renderMode();

for (const button of modeButtons) {
  if (button.id === "btn-toggle-mode") continue;
  button.addEventListener("click", () => {
    setMode(button.dataset.mode);
    if (button.dataset.mode === "settings-view" && memorySurfaceActive()) {
      window.selectStoragePanel("minds");
    }
  });
}

// Settings behaves like a modal surface: its close button returns to the mode
// the user came from, restores focus where possible and leaves any composer
// draft untouched — setMode only toggles section visibility.
element("settings-close").addEventListener("click", () => {
  const prior = settingsReturn;
  settingsReturn = null;
  setMode(prior && prior.mode !== "settings-view" ? prior.mode : "chat-workbench");
  const opener = prior?.opener;
  const fallback = element("native-question") || element("btn-toggle-mode");
  const target = opener instanceof HTMLElement && opener.isConnected ? opener : fallback;
  if (target) target.focus();
});

// The top sidebar button toggles between the IDE and the chat/workbench surface.
function toggleIdeChat() {
  setMode(mode === "files-view" ? "chat-workbench" : "files-view");
}
element("btn-toggle-mode").addEventListener("click", toggleIdeChat);

document.addEventListener("keydown", (event) => {
  if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && /^[123]$/.test(event.key)) {
    event.preventDefault();
    if (event.key === "1") {
      element("btn-toggle-mode").click();
      return;
    }
    if (event.key === "3") {
      setMode("settings-view");
      window.selectSettingsCategory?.("storage");
      window.selectStoragePanel?.("memories");
      return;
    }
    const button = modeButtons.find((item) => item.dataset.mode === "files-view");
    if (button) {
      setMode(button.dataset.mode);
      button.focus();
    }
  }
});

const widgetControls = [...document.querySelectorAll("[data-widget]")];
const positionControls = [...document.querySelectorAll("[data-widget-position]")];
const widthControls = [...document.querySelectorAll("[data-widget-width]")];
const memoryWidgetIds = ["remember-panel", "recall-panel", "ask-panel"];
const widgetLayouts = new Map();

function widgetLayout() {
  const id = activeView?.id;
  if (!id) return { order: memoryWidgetIds, widths: {}, hidden: {} };
  if (!widgetLayouts.has(id)) {
    let saved;
    try {
      saved = JSON.parse(localStorage.getItem(`control-room.widgets.${id}`));
    } catch {
      // Keep the default layout when storage is unavailable.
    }
    const validOrder = Array.isArray(saved?.order) && saved.order.length === memoryWidgetIds.length
      && memoryWidgetIds.every((widget) => saved.order.includes(widget));
    widgetLayouts.set(id, {
      order: [...(validOrder ? saved.order : memoryWidgetIds)],
      widths: Object.fromEntries(memoryWidgetIds.filter((widget) => saved?.widths?.[widget] === "full")
        .map((widget) => [widget, "full"])),
      hidden: Object.fromEntries(widgetControls.filter(({ dataset }) => saved?.hidden?.[dataset.widget] === true)
        .map(({ dataset }) => [dataset.widget, true])),
    });
  }
  return widgetLayouts.get(id);
}

function commitWidgetLayout(layout) {
  try {
    localStorage.setItem(`control-room.widgets.${activeView.id}`, JSON.stringify(layout));
  } catch {
    // Layout changes still apply for this visit.
  }
  applyWidgets();
}

function applyWidgets() {
  const { order, widths, hidden } = widgetLayout();
  const writable = Boolean(activeView && !activeView.readOnly);
  const unavailable = (id) => (id === "remember-panel" || id === "ask-panel") && !writable;
  for (const checkbox of widgetControls) {
    const id = checkbox.dataset.widget;
    checkbox.checked = !hidden[id];
    checkbox.disabled = !activeView || unavailable(id);
    element(id).hidden = !checkbox.checked || unavailable(id);
  }
  for (const select of positionControls) {
    const id = select.dataset.widgetPosition;
    select.value = String(order.indexOf(id));
    select.disabled = !activeView || unavailable(id);
  }
  for (const select of widthControls) {
    const id = select.dataset.widgetWidth;
    select.value = widths[id] || "half";
    select.disabled = !activeView || unavailable(id);
    element(id).dataset.width = select.value;
  }
  const parent = element("memory-widgets");
  if (order.some((id, position) => parent.children[position]?.id !== id)) {
    for (const id of order) parent.append(element(id));
  }
}

for (const checkbox of widgetControls) {
  checkbox.addEventListener("change", () => {
    if (!activeView) return;
    const layout = widgetLayout();
    layout.hidden[checkbox.dataset.widget] = !checkbox.checked;
    commitWidgetLayout(layout);
  });
}
for (const select of positionControls) {
  select.addEventListener("change", () => {
    if (!activeView) return;
    const layout = widgetLayout();
    const id = select.dataset.widgetPosition;
    layout.order.splice(layout.order.indexOf(id), 1);
    layout.order.splice(Number(select.value), 0, id);
    commitWidgetLayout(layout);
  });
}
for (const select of widthControls) {
  select.addEventListener("change", () => {
    if (!activeView) return;
    const layout = widgetLayout();
    layout.widths[select.dataset.widgetWidth] = select.value;
    commitWidgetLayout(layout);
  });
}

applyWidgets();
loadLibrary();

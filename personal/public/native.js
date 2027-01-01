"use strict";

const nativeStates = new Map();
const savedNativeDrafts = new Map();
const terminalStatuses = new Set(["completed", "failed", "cancelled"]);
const nativeLabels = {
  recovering: "Restoring the last turn…",
  queued: "Queued…",
  running: "Working…",
  approval: "Waiting for approval.",
  cancelling: "Stopping…",
  completed: "Turn finished.",
  failed: "Turn failed.",
  cancelled: "Turn stopped.",
};
let nativeView;
let runtimeSelection = 0;
let nativeMode = "chat-workbench";
const runtimeChoices = {};
const modelChoices = { "chat-workbench": "", "files-view": "" };
window.retainManualNativeRoute = (surface, preset) => {
  runtimeChoices[surface] = preset.runtimeId;
  modelChoices[surface] = preset.model || "";
};
let runtimeOptions = [];
let registryBusy = false;
let planModels = [];
let planAccountId = null;
let planModelsLoad = 0;

const nativeAttachments = window.Attachments.create({
  form: element("native-form"),
  textarea: element("native-question"),
  chips: element("native-chips"),
  picker: element("native-attach"),
  input: element("native-files"),
});

function nativeOption(value, label) {
  const option = document.createElement("option");
  option.value = value;
  option.textContent = label;
  return option;
}

function renderNativeProviderControls() {
  const runtime = element("native-runtime");
  const model = element("native-plan-model");
  const preset = window.activeCorePreset?.(nativeMode);
  const options = runtimeOptions.filter(({ aliasFor }) => !aliasFor).map(({ id, name, available }) => {
    const option = nativeOption(id, available === false ? `${name} (unavailable)` : name);
    option.disabled = available === false;
    return option;
  });
  runtime.replaceChildren(...(options.length ? options : [nativeOption("", "No CLI available")]));
  let selectedRuntime = runtimeChoices[nativeMode];
  if (!selectedRuntime) {
    try {
      selectedRuntime = sessionStorage.getItem(`control-room.runtime.${nativeMode}`);
    } catch {
      // Keep the selection in this page.
    }
  }
  const workbenchDefault = nativeMode === "chat-workbench" && runtimeOptions.find(
    (cli) => cli.family === "oh-my-pi" && !cli.aliasFor && cli.available !== false
  );
  const firstAvailable = workbenchDefault?.id || runtimeOptions.find(
    ({ available, aliasFor }) => available !== false && !aliasFor
  )?.id;
  if (preset && !runtimeOptions.some(({ id }) => id === preset.runtimeId)) {
    runtime.append(nativeOption(preset.runtimeId, "Preset runtime unavailable"));
  }
  runtime.value = preset?.runtimeId || (runtimeOptions.some(({ id }) => id === selectedRuntime) ? selectedRuntime : firstAvailable || "");
  runtime.disabled = !firstAvailable;
  if (nativeMode === "files-view") window.refreshIdeCore?.();
  model.replaceChildren(nativeOption("", "Runtime default"),
    ...planModels.map(({id, name}) => {
      const option = nativeOption(id, `${name} · Using ChatGPT plan`);
      option.disabled = true;
      return option;
    }));
  const selectedModel = preset ? preset.model : modelChoices[nativeMode];
  model.value = "";  // plan models are disabled; Codex uses its own config
  model.title = "Select your model — unavailable with Codex: set your model configuration inside Codex.";
  element("native-plan-control").hidden = runtime.value !== "codex" || !planModels.length;
  renderAttachmentWarning();
}

// The runtime this turn will actually route through: a card route in the IDE uses
// the card's CLI, everything else the runtime picker.
function nativeTurnRuntimeId() {
  const preset = window.activeCorePreset?.(nativeMode);
  return nativeMode === "files-view" && workspaceView && preset
    ? preset.cli
    : element("native-runtime").value;
}

// Announce an attached image the routed model cannot read, so it is sent as a note
// instead of pixels and never silently dropped. A card with a stored endpoint owns
// the decision; the runtime row speaks for the CLI/plan routes the store does not
// model.
function renderAttachmentWarning() {
  const preset = window.activeCorePreset?.(nativeMode);
  const runtime = runtimeOptions.find(({ id }) => id === nativeTurnRuntimeId());
  const vision = typeof preset?.vision === "boolean" ? preset.vision : runtime?.vision;
  const warning = vision === false && nativeAttachments.items.some((item) => item.kind === "image")
    ? "This model is set to text only, so the attached image is described as a note, not sent as pixels. Set image support under Settings → OpenAI-compatible providers."
    : "";
  show("native-attachment-warning", warning);
  element("native-attachment-warning").hidden = !warning;
}

function renderRuntimeRegistry() {
  const rows = runtimeOptions.filter(({ aliasFor }) => !aliasFor).map(({ name, available, source }) => {
    const row = document.createElement("li");
    const kind = source === "discovered" ? "Installed" : source === "custom" ? "Custom"
      : source === "configured" ? "Configured" : "";
    row.textContent = [name, available === false ? "Unavailable" : kind].filter(Boolean).join(" · ");
    return row;
  });
  element("runtime-list").replaceChildren(...rows);
}

async function loadNativeRuntimes(body, { refresh = false } = {}) {
  if (registryBusy) return;
  registryBusy = true;
  element("runtime-rescan").disabled = true;
  element("runtime-add").disabled = true;
  show("runtime-settings-status", body ? "Adding runtime…" : "Checking installed CLIs…");
  show("runtime-settings-error");
  try {
    const { runtimes } = await request(refresh && !body ? "/api/ide-runtimes?refresh=1" : "/api/ide-runtimes", { body });
    runtimeOptions = runtimes;
    renderRuntimeRegistry();
    document.dispatchEvent(new CustomEvent("core-catalog-change"));
    renderNativeProviderControls();
    changeNativeScope();
    if (body) {
      element("runtime-register").reset();
      show("runtime-settings-status", `Added ${body.name}.`);
    } else {
      show("runtime-settings-status", runtimeOptions.some(({ available }) => available !== false)
        ? "" : "No available CLI runtime found.");
    }
  } catch (error) {
    show("runtime-settings-status");
    show("runtime-settings-error", error.message);
  } finally {
    registryBusy = false;
    element("runtime-rescan").disabled = false;
    element("runtime-add").disabled = false;
  }
}

async function loadNativePlanModels(event) {
  const load = ++planModelsLoad;
  const accountId = event.detail.state === "connected" && event.detail.planUsage
    ? event.detail.account?.id || null : null;
  if (accountId !== planAccountId) {
    planAccountId = accountId;
    planModels = [];
    document.dispatchEvent(new CustomEvent("core-catalog-change"));
    renderNativeProviderControls();
    changeNativeScope();
  }
  if (!accountId) return;
  try {
    const { models } = await request("/api/chatgpt-auth/models");
    if (load !== planModelsLoad) return;
    planModels = Array.isArray(models) ? models.filter(({ id, name }) =>
      typeof id === "string" && typeof name === "string") : [];
    show("native-runtime-error");
  } catch (error) {
    if (load !== planModelsLoad) return;
    planModels = [];
    show("native-runtime-error", error.message);
  }
  document.dispatchEvent(new CustomEvent("core-catalog-change"));
  renderNativeProviderControls();
  changeNativeScope();
}

function newConversationState() {
  return {
    conversationId: null,
    sessionId: null,
    cursor: 0,
    status: "",
    error: "",
    capture: "",
    draft: "",
    turns: [],
    events: [],
    queued: [],
    approvals: new Map(),
    turnTools: 0,
    turnMemories: 0,
    turnIn: null,
    turnOut: null,
    contextUsed: 0,
    contextSize: 0,
    completedMs: 0,
    turnLast: "",
    seenToolIds: new Set(),
    seenMemoryIds: new Set(),
  };
}

function nativeStorageKey(key) {
  return `control-room.codex.${key}`;
}

function savedNativeState(key) {
  const state = newConversationState();
  try {
    const saved = JSON.parse(sessionStorage.getItem(nativeStorageKey(key)));
    const isId = (value) => typeof value === "string" && /^[0-9a-f]{32}$/.test(value);
    if (isId(saved?.conversationId)) {
      state.conversationId = saved.conversationId;
      state.needsTranscript = true;
      if (isId(saved.sessionId)) {
        state.sessionId = saved.sessionId;
        state.status = "recovering";
        state.turns.push({ answer: "" });
      }
    }
  } catch {
    // A fresh tab can start a conversation when storage is unavailable.
  }
  return state;
}

function storeNativeState(key, state) {
  try {
    const name = nativeStorageKey(key);
    if (state.conversationId) {
      const { conversationId, sessionId } = state;
      sessionStorage.setItem(name, JSON.stringify({ conversationId, sessionId }));
    } else {
      sessionStorage.removeItem(name);
    }
  } catch {
    // The current page can still keep the active conversation in memory.
  }
}

function layoutNativeFields(inIDE) {
  const actions = element("native-new").parentElement;
  const toolbar = element("ide-card").closest(".native-toolbar");
  const scope = element("native-scope");
  const header = element("native-heading").closest(".chat-header");
  actions.classList.toggle("ide-controls", inIDE);
  actions.querySelector(".ide-session span").classList.toggle("sr-only", !inIDE);
  header.hidden = inIDE;
  if (inIDE) {
    actions.prepend(scope);
    actions.insertBefore(toolbar, element("native-new"));
  } else {
    element("native-heading").parentElement.append(scope);
    header.append(toolbar);
  }

}

// Track only live starts and host-confirmed sessions, never checkpoint text.
function renderRolloverPreference(view) {
  const box = element("native-rollover");
  element("native-rollover-label").hidden = !view.workspaceId;
  box.disabled = true;
  box.checked = view.rollover = view.supportsRollover;
  show("native-rollover-support", "(automatic at 75% of reported context)");
}

function cancelRollover(view = nativeView) {
  const job = view?.rolloverJob;
  if (!job) return;
  view.rolloverJob = null;
  clearTimeout(job.timer);
  job.controller.abort();
  if (view === nativeView) {
    element("native-rollover-banner").hidden = true;
    element("native-ripcord").hidden = true;
    element("native-restart").hidden = true;
  }
}

element("native-rollover-cancel").addEventListener("click", () => {
  stopPendingRollover(nativeView, currentConversation());
});
// The host owns continuation, so leaving the page only stops browser reporting.
window.addEventListener("pagehide", () => cancelRollover());
function rolloverStatus(text) {
  show("native-rollover-status", text);
  element("native-rollover-banner").hidden = false;
}

function liveRollover(view, state, job) {
  return job && view.rolloverJob === job && view === nativeView && currentConversation() === state
    && mode === "files-view" && view.available && view.rollover
    && workspaceView?.id === view.workspaceId && state.conversationId === job.conversationId
    && state.sessionId === job.turnId && !state.needsTranscript && !state.stopping
    && !state.sending && !state.queued.length && !state.error;
}

function ripcordEligible(view, state, job) {
  return view?.workspaceId && view.supportsRollover && state?.status === "running"
    && state.sessionId && !state.starting && !state.approvals.size
    && liveRollover(view, state, job) && !job.waiting && !job.checkpoint;
}

function renderRipcord(view, state) {
  const button = element("native-ripcord");
  const job = view?.rolloverJob;
  button.hidden = !ripcordEligible(view, state, job);
  button.disabled = button.hidden || Boolean(job.ripcord);
  const restart = element("native-restart");
  restart.hidden = button.hidden || !state?.restartEnabled;
  restart.disabled = restart.hidden || button.disabled;
  button.textContent = job?.ripcord ? "Checkpoint pending…" : "Pull ripcord";
}

element("native-restart").addEventListener("click", () => requestCheckpoint(true));
element("native-ripcord").addEventListener("click", () => requestCheckpoint(false));

async function requestCheckpoint(restart) {
  const view = nativeView;
  const state = currentConversation();
  const job = view?.rolloverJob;
  if (!ripcordEligible(view, state, job) || job.ripcord || (restart && !state.restartEnabled)) return;
  const attempt = Symbol("ripcord");
  job.ripcord = attempt;
  renderRipcord(view, state);
  rolloverStatus(restart ? "Checkpoint requested. Control Room will restart after verification…" : "Requesting checkpoint…");
  try {
    await request(`${view.base}/${encodeURIComponent(state.sessionId)}/${restart ? "restart" : "ripcord"}`, {
      body: {}, signal: job.controller.signal,
    });
    // Only the event stream can confirm the checkpoint.
  } catch (error) {
    if (view !== nativeView || view.rolloverJob !== job || job.ripcord !== attempt || job.checkpoint) return;
    job.ripcord = null;
    rolloverStatus(`Checkpoint request failed: ${error.message}`);
    renderRipcord(view, state);
  }
}

// --- Memory versions: one quicksave slot per mind, IDE-only surface ---------

// undefined = not loaded yet, null = loaded with nothing usable, object = slot info.
let quicksaveInfo;
let quicksaveBusy = false;
let versionLoadError = "";

function humanBytes(value) {
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB"];
  let size = value;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
  return `${index && size < 10 ? size.toFixed(1) : Math.round(size)} ${units[index]}`;
}

function versionUsable() {
  return Boolean(nativeView && !activeView?.readOnly);
}

function versionRunning() {
  const state = currentConversation();
  return Boolean(state && turnRunning(state));
}

async function loadQuicksaveStatus() {
  const view = nativeView;
  if (!versionUsable()) {
    quicksaveInfo = null;
    renderVersionControls(versionRunning());
    return;
  }
  try {
    const info = await request("/api/storage/quicksave");
    if (view !== nativeView) return; // the scope moved on while asking
    quicksaveInfo = info && typeof info === "object" ? info : null;
    versionLoadError = "";
  } catch (error) {
    if (view !== nativeView) return;
    quicksaveInfo = null;
    versionLoadError = error.message;
    show("native-version-status", error.message);
  }
  renderVersionControls(versionRunning());
}

function syncVersionControls(running) {
  renderVersionControls(running);
  if (quicksaveInfo === undefined && versionUsable()) void loadQuicksaveStatus();
}

function renderVersionControls(running) {
  const save = element("native-quicksave");
  const load = element("native-quickload");
  if (!versionUsable()) {
    save.disabled = true;
    load.disabled = true;
    save.title = "Choose a mind with a writable memory store to keep versions.";
    load.title = save.title;
    return;
  }
  const info = quicksaveInfo;
  save.disabled = quicksaveBusy;
  save.title = info?.available
    ? `Replace the verified quicksave from ${formatHistoryStamp(info.created) || "—"} with a new snapshot`
    : "Save a verified snapshot of this mind's memory store";
  if (info === undefined) {
    load.disabled = true;
    load.title = "Checking the quicksave slot…";
    return;
  }
  if (!info?.available) {
    load.disabled = true;
    load.title = versionLoadError
      || (info?.exists ? `The quicksave is ${info.state} — save a new one first.` : "No quicksave yet — save one first.");
    return;
  }
  load.disabled = running;
  load.title = running
    ? "A turn is still active in this workspace."
    : `Restore the quicksave from ${formatHistoryStamp(info.created) || "—"} (${humanBytes(info.bytes)})`;
}

element("native-quicksave").addEventListener("click", () => void runQuicksave());
element("native-quickload").addEventListener("click", () => openQuickloadDialog());
element("quickload-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void confirmQuickload();
});
element("quickload-cancel").addEventListener("click", () => element("quickload-dialog").close());

async function runQuicksave() {
  if (!versionUsable() || quicksaveBusy) return;
  quicksaveBusy = true;
  renderVersionControls(versionRunning());
  show("native-version-status", "Saving a verified snapshot…");
  try {
    const result = await request("/api/storage/quicksave", { body: {} });
    show("native-version-status", `Quicksave saved${result?.bytes ? ` · ${humanBytes(result.bytes)}` : ""}.`);
    await loadQuicksaveStatus();
  } catch (error) {
    show("native-version-status", error.message);
  } finally {
    quicksaveBusy = false;
    renderVersionControls(versionRunning());
  }
}

function openQuickloadDialog() {
  const info = quicksaveInfo;
  if (!versionUsable() || !info?.available) return;
  show("quickload-dialog-detail", `${mindDisplayName()} · quicksave from ${formatHistoryStamp(info.created) || "—"} · ${humanBytes(info.bytes)}`);
  element("quickload-dialog-error").textContent = "";
  element("quickload-dialog").showModal();
}

async function confirmQuickload() {
  const button = element("quickload-confirm");
  if (button.disabled) return;
  button.disabled = true;
  element("quickload-dialog-error").textContent = "";
  try {
    await request("/api/storage/quickload", { body: { confirm: true } });
    element("quickload-dialog").close();
    show("native-version-status", `Restored ${mindDisplayName()} from its quicksave.`);
    await loadQuicksaveStatus();
    if (nativeView) nativeView.historyTask = loadNativeHistory(nativeView);
  } catch (error) {
    element("quickload-dialog-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function retryCheckpointId(view, state) {
  if (!view?.workspaceId || !view.available || !view.rollover || !view.supportsRollover || !state?.conversationId
      || state.needsTranscript || state.sending || state.stopping || state.queued.length || turnRunning(state)
      || view.rolloverJob?.waiting) return null;
  const id = state.turns.at(-1)?.checkpointId;
  return id && (!state.sessionId || id === state.sessionId) ? id : null;
}

// The host owns continuation: the browser only reports it and adopts the turn
// the host started. An explicit cancel or a disabled toggle stops the host.
function stopPendingRollover(view, state) {
  const job = view?.rolloverJob;
  cancelRollover(view);
  if (state) refreshNativeControls(state);
  if (!job?.checkpoint || !view?.workspaceId) return;
  request(`${view.base}/${encodeURIComponent(job.turnId)}/cancel`, { body: {} }).catch(() => {
    // The host keeps its own continuation decision when it cannot be reached.
  });
}

function resetTurnActivity(state) {
  state.eventsTruncated = false;
  state.turnTools = 0;
  state.turnMemories = 0;
  state.turnIn = null;
  state.turnOut = null;
  state.contextUsed = 0;
  state.contextSize = 0;
  state.completedMs = 0;
  state.phase = "";
  state.turnLast = "";
  state.seenToolIds = new Set();
  state.seenMemoryIds = new Set();
}

function trackRollover(view, state) {
  if (!view.rolloverJob && view.rollover && view.supportsRollover && mode === "files-view") {
    view.rolloverJob = { controller: new AbortController(),
      conversationId: state.conversationId, turnId: state.sessionId };
  }
}

function adoptContinued(view, state, sessionId) {
  if (!sessionId || state.sessionId === sessionId) return;
  cancelRollover(view);
  state.error = "";
  state.sessionId = sessionId;
  state.status = "queued";
  state.cursor = 0;
  state.replayAnswer = true;
  state.awaitingUser = false;
  state.startedAt = Date.now();
  state.turns.push({ question: "Resume from your verified checkpoint.", answer: "",
    speaker: view.mindName, created: new Date(state.startedAt).toISOString() });
  resetTurnActivity(state);
  state.approvals.clear();
  state.capture = "";
  trackRollover(view, state);
  storeNativeState(view.key, state);
  renderNativeScope();
  refreshNativeControls(state);
  loadNativeHistory(view);
  pollNative(view);
}

element("native-resume-checkpoint").addEventListener("click", async () => {
  const view = nativeView, state = currentConversation();
  const turnId = retryCheckpointId(view, state);
  if (!turnId || mode !== "files-view" || workspaceView?.id !== view.workspaceId) return;
  cancelRollover(view);
  const route = nativeMemoryRoute(view);
  const valid = () => nativeView === view && currentConversation() === state;
  const job = { controller: new AbortController(), checkpoint: true, resume: true,
    waiting: true, conversationId: state.conversationId, turnId };
  view.rolloverJob = job;
  window.showMemoryNotice(route);
  if (!valid() || view.rolloverJob !== job) return cancelRollover(view);
  state.error = "";
  state.sessionId = turnId;
  state.status = "completed";
  job.waiting = false;
  finishRollover(view, state);
  refreshNativeControls(state);
});

function finishRollover(view, state) {
  const job = view.rolloverJob;
  if (!job?.checkpoint || state.status !== "completed" || !liveRollover(view, state, job)) {
    cancelRollover(view);
    return;
  }
  if (job.waiting) return;
  job.waiting = true;
  rolloverStatus("Waiting for Mycelium to verify the checkpoint…");
  const waitingSince = Date.now();
  let adoptionDelay = 0;
  async function check() {
    if (view.rolloverJob !== job) return;
    if (!liveRollover(view, state, job)) return cancelRollover(view);
    try {
      const result = await request(`${view.base}/${encodeURIComponent(job.turnId)}/rollover`, {
        body: {
          workspaceId: view.workspaceId, resume: Boolean(job.resume),
        },
        signal: job.controller.signal,
      });
      if (view.rolloverJob !== job) return;
      const continuation = result.continuation;
      if (continuation?.sessionId) return adoptContinued(view, state, continuation.sessionId);
      if (continuation?.state === "failed") {
        throw new Error(continuation.message || "The continuation did not start.");
      }
      const elapsed = Math.floor((Date.now() - waitingSince) / 1000);
      if (elapsed >= 600) throw new Error("Still waiting for memory. Use Resume checkpoint to retry.");
      if (result.ready === true) {
        // Verified: the host resumes on its own; this banner only reports it.
        rolloverStatus("Checkpoint verified. Control Room is resuming this task…");
        // Check immediately once, then back off while the host starts the turn.
        job.timer = setTimeout(check, adoptionDelay);
        adoptionDelay = Math.min(1000, adoptionDelay + 250);
      } else if (result.ready === false) {
        rolloverStatus(`Saving checkpoint to Mycelium… ${elapsed}s elapsed. The host is still preparing the continuation.`);
        job.timer = setTimeout(check, 1000);
      } else throw new Error("Invalid checkpoint response.");
    } catch (error) {
      if (view.rolloverJob !== job) return;
      if ((error.name === "TypeError" || [502, 503, 504].includes(error.status))
          && Date.now() - waitingSince < 600000 && !job.controller.signal.aborted) {
        rolloverStatus("Reconnecting to Control Room…");
        job.timer = setTimeout(check, 1500);
        return;
      }
      cancelRollover(view);
      state.error = `Continuation stopped: ${error.message}`;
      refreshNativeControls(state);
    }
  }
  check();
}

function changeNativeScope() {
  cancelRollover();
  layoutNativeFields(false);
  element("native-editor-context").hidden = nativeMode !== "files-view";
  element("native-context-kind").value = "none";
  show("native-history-error");
  nativeView?.controller.abort();
  clearTimeout(nativeView?.timer);
  nativeView = null;
  if (nativeMode === "chat-workbench" && window.personalDashboard?.isPersonal?.()) {
    refreshRunningCore();
    return;
  }
  if (!activeView || activeView.readOnly || (nativeMode === "files-view" && !workspaceView)) {
    if (window.personalDashboard?.isPersonal?.()) element("core-select-local").disabled = false;
    const message = activeView?.readOnly
      ? "Choose a mind with a writable memory store to start a conversation."
      : !activeView ? "Choose a mind to start a conversation."
        : "Choose a workspace for the IDE agent.";
    show("native-scope", message);
    element("native-scope").removeAttribute("title");
    element("native-panel").hidden = true;
    element("native-question").value = "";
    for (const id of ["native-history", "native-approvals", "native-activity"]) element(id).replaceChildren();
    show("native-status");
    show("native-error");
    show("native-capture");
    renderAttachmentWarning();
    quicksaveInfo = null;
    versionLoadError = "";
    renderVersionControls(false);
    refreshRunningCore();
    return;
  }

  const workspace = nativeMode === "files-view" ? workspaceView : null;
  const workspaceId = workspace?.id ?? null;
  const preset = window.activeCorePreset?.(nativeMode);
  const cardRoute = workspaceId && preset ? {
    runtimeId: preset.runtimeId, model: preset.model ?? null,
    provider: preset.provider, effort: preset.effort ?? null,
  } : null;
  const runtimeId = cardRoute ? preset.cli : element("native-runtime").value;
  const model = runtimeId === "codex" || cardRoute?.provider === "chatgpt-plan" ? (preset ? preset.model || "" : element("native-plan-model").value) : "";
  const selectedPlanModel = planModels.find(({ id }) => id === model);
  const modelAvailable = !model || Boolean(selectedPlanModel &&
    (!preset?.effort || selectedPlanModel.reasoningEfforts?.includes(preset.effort)));
  const binding = [activeView.id, workspaceId];
  if (runtimeId !== "codex" || model) binding.push(runtimeId, model, model ? planAccountId : null);
  if (preset?.effort) binding.push(preset.effort);
  if (preset) binding.push(preset.id);
  if (cardRoute) binding.push(cardRoute);
  const key = JSON.stringify(binding);
  if (!nativeStates.has(key)) nativeStates.set(key, savedNativeState(key));
  const runtime = runtimeOptions.find(({ id }) => id === runtimeId);
  // The personal dashboard's IDE agent runs Mercury's Agentic core and nothing
  // else: when that core is unset or unavailable the composer stays disabled
  // with the reason shown, rather than falling back to a CLI runtime.
  const missing = agenticMissing();
  nativeView = {
    key, base: `${activeView.base}/native`, workspaceId, runtimeId, model,
    available: Boolean(runtime && runtime.available !== false && modelAvailable) && !missing,
    supportsRollover: Boolean(workspaceId),
    presetId: preset?.id, effort: preset?.effort || null, cardRoute,
    identityId: activeView.identity?.id || null, mindName: mindDisplayName(), controller: new AbortController(),
  };
  renderRolloverPreference(nativeView);
  const isWorkbenchChat = nativeMode === "chat-workbench";
  const scopeLabel = isWorkbenchChat
    ? (preset?.name || "Chat")
    : `${workspace?.name || "No workspace"}${model ? " · Using ChatGPT plan" : ""}`;
  show("native-scope", scopeLabel);
  show("native-runtime-error", missing);
  element("native-scope").title = scopeLabel;
  show("native-heading", isWorkbenchChat ? "Chat" : "Agent chat");
  const composerLabel = `Message to ${mindDisplayName()}`;
  show("native-question-label", composerLabel);
  element("native-question").placeholder = composerLabel;
  element("native-panel").hidden = false;
  if (!isWorkbenchChat) layoutNativeFields(true);
  renderNativeScope();
  renderAttachmentWarning();
  nativeView.historyTask = loadNativeHistory(nativeView);
  loadActiveTasks();
  void loadQuicksaveStatus();
  refreshRunningCore();
  if (!currentConversation().needsTranscript) pollNative(nativeView);
}

function nativeMemoryRoute(view) {
  if (!view?.runtimeId) return null;
  return view.presetId ? { presetId: view.presetId }
    : { runtimeId: view.runtimeId, provider: view.model ? "chatgpt-plan" : "configured" };
}

function bindingBody(view) {
  return {
    workspaceId: view.workspaceId,
    runtimeId: view.runtimeId,
    provider: view.model ? "chatgpt-plan" : view.presetId ? "configured" : undefined,
    model: view.model || (view.presetId ? null : undefined),
    effort: view.presetId ? view.effort : undefined,
    ...view.cardRoute,
    presetId: view.presetId,
    identityId: view.identityId,
  };
}

// Readable history labels: the host supplies the conversation title, this adds how
// recent the row is and what state it is in.
const HISTORY_STATUS_LABELS = {
  running: "Running", approval: "Needs approval", decision: "Needs decision",
  checkpoint: "Checkpoint", delegated: "Delegated",
  done: "Done", cancelled: "Cancelled", failed: "Failed",
};

function formatHistoryStamp(value) {
  const when = new Date(value || "");
  if (Number.isNaN(when.getTime())) return "";
  const minutes = Math.round((Date.now() - when.getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  if (minutes < 60 * 24) return `${Math.floor(minutes / 60)}h ago`;
  return when.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function historyEntryLabel(row) {
  const title = (row.title || "").trim() || "Untitled conversation";
  return [title, formatHistoryStamp(row.updated || row.created), HISTORY_STATUS_LABELS[row.status] || ""]
    .filter(Boolean).join(" · ");
}

function showSavedNativeHistory(view, state) {
  const selector = element("native-conversations");
  const history = view.history || [];
  // Discovery refreshes on a timer; an unchanged list must not rebuild the select
  // and close a dropdown the user has open.
  const signature = JSON.stringify([
    state.conversationId, state.turns[0]?.question || "",
    history.map(({ id, title, updated, created, status }) => [id, title, updated || created || "", status || ""]),
  ]);
  if (view.historySignature === signature) return;
  view.historySignature = signature;
  const choices = history.map((row) => {
    const entry = nativeOption(row.id, historyEntryLabel(row));
    entry.title = [row.title, row.updated || row.created, HISTORY_STATUS_LABELS[row.status] || ""].filter(Boolean).join(" · ");
    return entry;
  });
  if (state.conversationId && !history.some(({ id }) => id === state.conversationId)) {
    choices.unshift(nativeOption(state.conversationId, state.turns[0]?.question || "Current conversation"));
  }
  selector.replaceChildren(nativeOption("", "Unsaved conversation"), ...choices);
  selector.value = state.conversationId || "";
  const selected = selector.selectedOptions[0];
  selector.title = selected?.title || selected?.textContent || "";
}

// ---- Active tasks -----------------------------------------------------------
// One authoritative feed from the host: live turns, pending approvals, durable
// decision and checkpoint records — across every workspace. The toolbar count
// and the panel both render that feed; neither is inferred here.
const activeTaskState = { tasks: [], count: 0, loading: false, loaded: false, generation: 0 };

// The core a live task is bound to, exactly as the host feed reports it. A
// running task keeps its own verified binding; the dashboard reads its name
// rather than offering a selector that could re-route it.
function boundTask(state) {
  return (activeTaskState.tasks || []).find((task) => task.conversationId === state?.conversationId) || null;
}

function corePresetName(presetId) {
  return presetId ? window.corePresetById?.(presetId)?.name || null : null;
}

// Read-only IDE core text: the live task's own core, else the core of the turn
// sitting in the composer, else nothing (the dashboard then names its Agentic
// core). Only the personal dashboard's IDE surface has this readout.
function refreshRunningCore() {
  const dashboard = window.personalDashboard;
  if (!dashboard?.isPersonal?.() || nativeMode !== "files-view") {
    dashboard?.setRunningCore?.(null);
    return;
  }
  const state = currentConversation();
  const task = boundTask(state);
  const binding = task || (state?.sessionId ? nativeView : null);
  dashboard.setRunningCore?.((binding && (corePresetName(binding.presetId) || binding.runtimeId)) || null);
}

// Why the IDE agent cannot start on the personal dashboard, in the host's words.
// The Agentic core is Mercury's and this host has no substitute: unset or
// unavailable disables the composer instead of falling back to a CLI default.
function agenticMissing() {
  if (nativeMode !== "files-view" || !window.personalDashboard?.isPersonal?.()) return "";
  const status = window.personalDashboard.agenticState?.();
  if (status?.state !== "unset" && status?.state !== "unavailable") return "";
  return status.reason || "No agentic core is available for the IDE.";
}

function activeTaskBadges(task) {
  return [...new Set(Array.isArray(task?.states) ? task.states : [])]
    .map((state) => HISTORY_STATUS_LABELS[state] || "")
    .filter(Boolean);
}

function activeTaskRow(task) {
  const item = document.createElement("li");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "active-task";
  button.dataset.taskId = task.id || task.turnId || "";
  const title = document.createElement("span");
  title.className = "active-task-title";
  title.textContent = (task.title || "").trim() || task.question || "Untitled conversation";
  const meta = document.createElement("span");
  meta.className = "active-task-meta";
  meta.textContent = [
    task.workspaceName || task.runtimeId || "No workspace",
    task.live ? "Live · " + String(task.turnId).slice(0, 8) : "",
    formatHistoryStamp(task.updated || task.created),
    task.origin === "mercury" ? "Mercury" : "",
  ].filter(Boolean).join(" · ");
  const badges = document.createElement("span");
  badges.className = "active-task-badges";
  for (const label of activeTaskBadges(task)) {
    const badge = document.createElement("span");
    badge.className = "active-task-badge";
    badge.textContent = label;
    badges.append(badge);
  }
  button.append(title, meta, badges);
  button.title = [task.question, task.workspaceId || "No workspace"].filter(Boolean).join("\n");
  if (!task.conversationId || (task.live && !task.workspaceId && task.core === "card-chat")) {
    // External chat sessions can have no navigable IDE conversation.
    button.addEventListener("click", () => {
      show("active-tasks-status", [
        task.question || task.title || "External chat",
        task.runtimeId, task.turnId, task.live ? "Live session" : "No live session",
        task.created && "Started " + formatHistoryStamp(task.created),
      ].filter(Boolean).join(" · "));
    });
  } else {
    button.addEventListener("click", () => openActiveTask(task));
  }
  item.append(button);
  // A pending decision with no live session was left behind by a restart: no
  // runtime can answer it, so the reader can only dismiss it, which cancels the
  // decision through the same route the host resolves an orphan with.
  if ((task.live || task.decisionId) && task.turnId) {
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.className = "active-task-dismiss";
    dismiss.textContent = task.live ? "Stop" : "Dismiss";
    dismiss.title = task.live ? "Stop this running turn" : "Cancel this unanswered decision";
    dismiss.addEventListener("click", async () => {
      try {
        await request(`${activeView.base}/native/${encodeURIComponent(task.turnId)}/cancel`, { body: {} });
      } catch (error) {
        show("active-tasks-error", error.message);
        return;
      }
      await loadActiveTasks({ announce: true });
    });
    item.append(dismiss);
  }
  return item;
}

function renderActiveTasks() {
  const button = element("active-tasks-open");
  const count = activeTaskState.count;
  button.classList.toggle("has-tasks", count > 0);
  button.setAttribute("aria-label", `Active tasks: ${count} ${count === 1 ? "task" : "tasks"}`);
  show("active-tasks-count", String(count));
  element("active-tasks-list").replaceChildren(...activeTaskState.tasks.map(activeTaskRow));
  show("active-tasks-status", activeTaskState.tasks.length ? "" :
    activeTaskState.loaded ? "Nothing is running or waiting." : "Checking…");
  refreshRunningCore();
}

async function loadActiveTasks({ announce = false } = {}) {
  if (activeTaskState.loading || !activeView?.id) return;
  activeTaskState.loading = true;
  const generation = ++activeTaskState.generation;
  try {
    const feed = await request(`${activeView.base}/active-tasks`);
    if (generation !== activeTaskState.generation) return;
    const tasks = (Array.isArray(feed?.tasks) ? feed.tasks : []).filter((task) => task?.conversationId || task?.turnId);
    activeTaskState.tasks = tasks;
    activeTaskState.count = Number.isFinite(feed?.count) ? feed.count : tasks.length;
    activeTaskState.loaded = true;
    show("active-tasks-error");
    renderActiveTasks();
  } catch (error) {
    if (generation !== activeTaskState.generation) return;
    if (announce) show("active-tasks-error", error.message);
  } finally {
    activeTaskState.loading = false;
  }
}

function openActiveTasks() {
  element("active-tasks-panel").showModal();
  element("active-tasks-open").setAttribute("aria-expanded", "true");
  renderActiveTasks();
  loadActiveTasks({ announce: true });
}

function closeActiveTasks() {
  const panel = element("active-tasks-panel");
  if (panel.open) panel.close();
  element("active-tasks-open").setAttribute("aria-expanded", "false");
}

// Open a saved conversation through the same path the picker uses, so the
// transcript is read back from the host instead of replayed from memory.
function selectNativeConversation(view, conversationId, { refresh = false } = {}) {
  if (!view || !conversationId) return;
  const current = currentConversation();
  const same = current?.conversationId === conversationId;
  if (same && (!refresh || current.starting || current.sending || current.stopping)) return;
  const selected = newConversationState();
  selected.conversationId = conversationId;
  selected.needsTranscript = true;
  if (same) {
    selected.draft = current.draft;
    selected.queued = current.queued;
  } else {
    selected.draft = savedNativeDrafts.get(nativeDraftKey(view, conversationId)) || "";
  }
  nativeStates.set(view.key, selected);
  storeNativeState(view.key, selected);
  changeNativeScope();
}

function hasNativeOption(select, value) {
  return Boolean(select) && Array.from(select.options || [], (entry) => entry.value).includes(value);
}

function activeTaskViewReady(task) {
  return Boolean(nativeView)
    && (!task.workspaceId || nativeView.workspaceId === task.workspaceId)
    // The personal dashboard has no core selector to adopt a task's core into:
    // the workspace alone has to match before its conversation can be opened.
    && (window.personalDashboard?.isPersonal?.()
      || ((!task.runtimeId || nativeView.runtimeId === task.runtimeId)
        && (!task.presetId || nativeView.presetId === task.presetId)));
}

// Navigate to the workspace and conversation a task already belongs to. The task
// keeps running: nothing here cancels, stops, re-binds or re-routes it, and its own
// core is adopted only so the conversation renders in its own context.
async function openActiveTask(task) {
  closeActiveTasks();
  if (!task?.conversationId) return;
  const workspaces = element("workspace-select");
  if (task.workspaceId && hasNativeOption(workspaces, task.workspaceId) && workspaces.value !== task.workspaceId) {
    workspaces.value = task.workspaceId;
    workspaces.dispatchEvent(new Event("change"));
  }
  if (mode !== "files-view") setMode("files-view");
  const cards = element("core-preset-select");
  // The personal dashboard has no IDE core selector: a task's own core is shown
  // read-only and never adopted into a control that no longer exists.
  if (!window.personalDashboard?.isPersonal?.()) {
    if (task.presetId) {
      if (hasNativeOption(cards, task.presetId) && window.activeCorePreset?.("files-view")?.id !== task.presetId) {
        cards.value = task.presetId;
        cards.dispatchEvent(new Event("change"));
      }
    } else if (task.runtimeId) {
      await selectManualNativeRoute(task.runtimeId, task.model || "");
    }
  }
  // The view rebinds asynchronously (memory authorization, history load), so wait
  // briefly for the task's own route before opening its conversation.
  for (let attempt = 0; attempt < 40 && !activeTaskViewReady(task); attempt++) {
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  selectNativeConversation(nativeView, task.conversationId, { refresh: true });
}

async function loadNativeHistory(view) {
  if (!view.runtimeId || (view.model && !view.available)) return;
  const state = currentConversation();
  const generation = {};
  view.historyGeneration = generation;
  const current = () => nativeView === view && view.historyGeneration === generation && currentConversation() === state;
  try {
    const { conversations } = await request(`${view.base}/history`, {
      body: bindingBody(view), signal: view.controller.signal,
    });
    if (!current()) return;
    view.history = conversations;
    showSavedNativeHistory(view, state);
    if (!state.needsTranscript || !state.conversationId) return;
    const row = conversations.find(({ id }) => id === state.conversationId);
    if (!row) {
      state.conversationId = null;
      state.sessionId = null;
      state.status = "";
      state.turns = [];
      storeNativeState(view.key, state);
      show("native-history-error", "That conversation is unavailable for this runtime and workspace.");
      return;
    }
    const detail = await request(`${activeView.base}/conversations/${encodeURIComponent(state.conversationId)}`, {
      signal: view.controller.signal,
    });
    if (!current()) return;
    // History and transcript are separate reads. A handoff can land between them.
    const last = detail.turns.at(-1);
    state.sessionId = last?.state === "running" || last?.continuation?.state === "pending"
      ? last.id
      : last?.continuation?.sessionId || row.activeSessionId;
    state.cursor = 0;
    state.status = state.sessionId ? "recovering" : "";
    state.turns = detail.turns.map(savedTurn);
    const running = detail.turns.findLast(({ state }) => state === "running");
    state.replayAnswer = Boolean(running) || Boolean(state.sessionId && !detail.turns.some(({ id }) => id === state.sessionId));
    if (state.replayAnswer && !running) state.turns.push({ answer: "" });
    state.events = detail.turns.filter(({ activity }) => activity).map(({ activity }) =>
      ({ type: "tool", name: "Saved activity", detail: activity }));
    storeNativeState(view.key, state);
  } catch (error) {
    if (!current()) return;
    if (error.status === 404) {
      window.clearStaleWorkspace?.();
      show("native-history-error", "That workspace is no longer available. Choose a workspace to continue.");
      return;
    }
    show("native-history-error", error.message);
  } finally {
    if (!current()) return;
    if (state.needsTranscript) {
      state.needsTranscript = false;
      renderNativeScope();
      pollNative(view);
    }
  }
}

function savedTurn(turn) {
  return {
    checkpointId: turn.state === "complete" && turn.answer?.includes("[MYCELIUM_CHECKPOINT]") && !turn.answer.includes("\nWaiting for your reply:\n") ? turn.id : null,
    question: turn.question, answer: turn.state === "running" ? "" : turn.answer || "",
    steers: turn.steers || [],
    evidence: turn.evidence, error: turn.error, provenance: turn.provenance, core: turn.core,
    created: turn.created,
  };
}

async function reconcileNativeTranscript(view, state, sessionId) {
  if (!state.conversationId) return;
  try {
    const detail = await request(`${activeView.base}/conversations/${encodeURIComponent(state.conversationId)}`, {
      signal: view.controller.signal,
    });
    if (nativeView !== view || currentConversation() !== state || state.sessionId !== sessionId || state.starting) return;
    const last = detail.turns.at(-1);
    if (last?.id !== sessionId || last.state === "running") return;
    state.turns = detail.turns.map(savedTurn);
    renderNativeTranscript(state);
    refreshNativeControls(state);
  } catch {
    // Live events remain visible if durable history is temporarily unavailable.
  }
}

function currentConversation() {
  return nativeView && nativeStates.get(nativeView.key);
}

function turnRunning(state) {
  return Boolean(state.starting || (state.sessionId && !terminalStatuses.has(state.status)));
}

function dispatchQueuedTurn(view, state) {
  if (view !== nativeView || currentConversation() !== state) return;
  if (state.awaitingUser || !state.queued?.length || turnRunning(state)) return;
  const next = state.queued.shift();
  refreshNativeControls(state);
  startNativeTurn(view, state, next.question, { ...next, queued: true }).then((sent) => {
    if (sent) return;
    state.queued.unshift(next);
    if (view === nativeView && currentConversation() === state) refreshNativeControls(state);
  });
}

async function steerNativeTurn(view, state, question) {
  state.error = "";
  refreshNativeControls(state);
  try {
    await request(`${view.base}/${encodeURIComponent(state.sessionId)}/steer`, { body: { message: question } });
    if (view === nativeView && currentConversation() === state) {
      // Attach the steer to the running turn so it renders inline and matches
      // the persisted record (which the runtime writes on accept).
      const turn = [...state.turns].reverse()
        .find((entry) => entry.question !== undefined || entry.answer !== undefined);
      if (turn) {
        turn.steers = turn.steers || [];
        turn.steers.push({ text: question, offset: (turn.answer || "").length });
      }
      renderNativeTranscript(state);
    }
  } catch (error) {
    // The runtime can't steer (or the turn just ended): queue for the next turn.
    state.queued.push({ question });
    if (error.status && error.status !== 400 && error.status !== 404) state.error = error.message;
  } finally {
    if (view === nativeView && currentConversation() === state) {
      state.draft = "";
      element("native-question").value = "";
      refreshNativeControls(state);
      dispatchQueuedTurn(view, state);
    }
  }
}

function nativeDetail(detail) {
  return typeof detail === "string" ? detail : detail == null ? "" : JSON.stringify(detail, null, 2);
}

function block(title, text, className, tag = "div", options = {}) {
  const container = document.createElement(tag);
  const heading = document.createElement("h3");
  const content = document.createElement(options.markdown ? "div" : "p");
  container.className = className;
  heading.textContent = title;
  content.className = options.markdown ? "memory-text markdown-body" : "memory-text";
  if (options.markdown && window.Markdown) window.Markdown.renderInto(content, text);
  else content.textContent = text;
  container.append(heading, content);
  return container;
}

// Compact per-message timestamp (local HH:MM, or "Mon D HH:MM" off today) with
// the full timestamp in the tooltip.
function appendChatTime(container, created, anchor) {
  const when = created ? new Date(created) : null;
  if (!when || Number.isNaN(when.getTime())) return;
  const time = document.createElement("time");
  time.className = "chat-time";
  time.dateTime = when.toISOString();
  time.title = when.toLocaleString();
  const today = new Date();
  const clock = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  time.textContent = when.toDateString() === today.toDateString()
    ? clock
    : `${when.toLocaleDateString([], { month: "short", day: "numeric" })} ${clock}`;
  if (anchor) anchor.after(time);
  else container.append(time);
}

// A running turn can sit silent for minutes; a live elapsed readout makes it
// read as progressing rather than dead. The start comes from the moment we sent
// the turn, falling back to the last turn's persisted `created` on reattach.
function formatNativeElapsed(ms) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  if (hours) return `${hours}h ${minutes}m ${seconds}s`;
  if (minutes) return `${minutes}m ${seconds}s`;
  return `${seconds}s`;
}

// Compact token counts for the strip: 940 → "940", 12400 → "12.4k", 1.2e6 → "1.2M".
function formatNativeCount(n) {
  const value = Math.max(0, Math.round(Number(n) || 0));
  if (value >= 1e6) return `${(value / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
  if (value >= 1e3) return `${(value / 1e3).toFixed(1).replace(/\.0$/, "")}k`;
  return String(value);
}

function nativeTurnStarted(state) {
  if (state.startedAt) return state.startedAt;
  const created = state.turns.at(-1)?.created;
  const parsed = created ? Date.parse(created) : NaN;
  return Number.isNaN(parsed) ? null : parsed;
}

function setNativeStatus(state) {
  const node = element("native-status");
  if (state.starting) {
    node.textContent = "Starting…";
    return;
  }
  if (state.status === "running") {
    const started = nativeTurnStarted(state);
    const mode = state.executionMode === "native" ? "Native host · " : state.executionMode === "confined" ? "Sandbox · " : "";
    node.textContent = mode + (state.phase || "Working…");
    if (started) {
      const elapsed = document.createElement("span");
      elapsed.className = "native-elapsed";
      elapsed.textContent = ` ${formatNativeElapsed(Date.now() - started)}`;
      node.append(elapsed);
    }
    return;
  }
  node.textContent = nativeLabels[state.status] || (nativeView.available ? "" : "Choose an available CLI runtime.");
  // Once the turn ends, keep the total duration visible after the label.
  if (state.completedMs > 0) {
    const took = document.createElement("span");
    took.className = "native-elapsed";
    took.title = "Completion time";
    took.textContent = ` ${formatNativeElapsed(state.completedMs)}`;
    node.append(took);
  }
}

let nativeElapsedTimer = null;

function syncNativeElapsedTimer() {
  const state = currentConversation();
  const ticking = Boolean(state && state.status === "running" && !state.starting && nativeTurnStarted(state));
  if (ticking && !nativeElapsedTimer) {
    nativeElapsedTimer = window.setInterval(() => {
      const current = currentConversation();
      if (current && current.status === "running" && !current.starting) setNativeStatus(current);
      else syncNativeElapsedTimer();
    }, 1000);
  } else if (!ticking && nativeElapsedTimer) {
    window.clearInterval(nativeElapsedTimer);
    nativeElapsedTimer = null;
  }
}

new MutationObserver(() => {
  renderAttachmentWarning();
  const state = nativeView && currentConversation();
  if (state && turnRunning(state)) refreshNativeControls(state);
}).observe(element("native-chips"), { childList: true });

function refreshNativeControls(state) {
  const running = turnRunning(state);
  if (nativeView.workspaceId && window.personalDashboard?.isPersonal?.()) {
    element("core-select-local").disabled = running;
  }
  renderRipcord(nativeView, state);
  refreshRunningCore();
  syncVersionControls(running);
  element("native-resume-checkpoint").hidden = !retryCheckpointId(nativeView, state);
  element("native-new").disabled = running && !state.needsTranscript;
  element("native-stop").disabled = state.starting || !running || !state.sessionId || state.status === "cancelling" || state.stopping;
  element("native-send").disabled = state.needsTranscript || state.sending || state.starting || !nativeView.available;
  element("native-conversations").disabled = state.starting;
  element("native-question").readOnly = state.sending || !nativeView.available;
  element("native-context-kind").disabled = running;
  const followUp = running && nativeAttachments.items.length > 0;
  const send = element("native-send");
  const queue = element("native-queue");
  queue.hidden = !running;
  queue.disabled = !running || send.disabled;
  queue.title = "Send after this turn finishes (Ctrl+Shift+Enter)";
  send.disabled ||= followUp;
  send.textContent = running ? "Steer" : state.conversationId ? "Continue conversation" : "Send";
  send.title = followUp ? "Attachments require Queue" : running
    ? "Send at the agent’s next step, or queue if unavailable (Ctrl+Enter)" : "Send (Ctrl+Enter)";
  setNativeStatus(state);
  syncNativeElapsedTimer();
  show("native-error", state.error || (state.eventsTruncated ? "Some earlier agent events are unavailable." : ""));
  const queued = state.queued?.length || 0;
  renderQueuedFollowUps(state, nativeView.workspaceId);
  show("native-capture", followUp ? "Files go with the next message, not into the running turn." : queued
    ? state.awaitingUser ? "Queue paused until you reply." : `${queued} message${queued > 1 ? "s" : ""} queued — will send when this turn finishes.`
    : running ? "Steer at the next step · Queue for the next turn"
    : state.capture || "Exchanges are saved to memory.");
  renderActivityStrip(state);
}

function renderNativeScope() {
  const state = currentConversation();
  showSavedNativeHistory(nativeView, state);
  element("native-question").value = state.draft;
  renderNativeTranscript(state);
  element("native-activity").replaceChildren();
  for (const event of state.events) showNativeActivity(event);
  renderApprovals(state);
  element("chat-history").scrollTop = element("chat-history").scrollHeight;
  refreshNativeControls(state);
}

function renderNativeTranscript(state) {
  const scroller = element("chat-history");
  const nearEnd = nearChatEnd(scroller);
  const history = element("native-history");
  history.replaceChildren();
  for (const turn of state.turns) addNativeTurn(turn);
  if (nearEnd) scroller.scrollTop = scroller.scrollHeight;
}

function renderApprovals(state) {
  element("native-approvals").replaceChildren();
  for (const approval of state.approvals.values()) addApproval(nativeView, state, approval);
}

function steerPieces(turn) {
  // Split the answer at each steer's offset so a mid-turn steer renders where it
  // actually landed — between the answer text on either side of it.
  const answer = turn.answer || "";
  const steers = (turn.steers || [])
    .map((steer) => (typeof steer === "string" ? { text: steer, offset: 0 } : steer))
    .sort((a, b) => (a.offset || 0) - (b.offset || 0));
  const pieces = [];
  let cursor = 0;
  for (const steer of steers) {
    const at = Math.max(cursor, Math.min(steer.offset || 0, answer.length));
    pieces.push({ kind: "answer", text: answer.slice(cursor, at) });
    pieces.push({ kind: "steer", text: steer.text });
    cursor = at;
  }
  pieces.push({ kind: "answer", text: answer.slice(cursor) });
  return pieces;
}

function latestAnswerTail(turn) {
  const answer = turn.answer || "";
  const last = (turn.steers || []).reduce(
    (max, steer) => Math.max(max, Math.min((typeof steer === "string" ? 0 : steer.offset) || 0, answer.length)), 0);
  return answer.slice(last);
}

function displayAttachmentNote(note) {
  return (note || "").replace(/^!\[.*?\]\(data:image\/.*$/gm, "");
}

function renderQueuedFollowUps(state, workspaceId) {
  const list = element("native-queued");
  const entries = state.queued || [];
  list.hidden = !entries.length;
  if (list.children.length === entries.length && entries.every((entry, i) => list.children[i].entry === entry)) return;
  list.replaceChildren(...entries.map((entry, i) => {
    const row = document.createElement("div");
    row.entry = entry;
    const label = document.createElement("strong");
    label.textContent = `Queued follow-up ${i + 1} · after this turn`;
    const body = document.createElement("div");
    const {text, images} = nativeImageMessage(entry.question + displayAttachmentNote(entry.attachmentNote), workspaceId);
    body.textContent = text;
    row.append(label, body);
    if (images.length) row.append(nativeImageRow(images));
    return row;
  }));
}

function nativeImageMessage(question, workspaceId) {
  const marker = "[Attached files]\n";
  const index = question.lastIndexOf(marker);
  if (!workspaceId || index < 0) return { text: question, images: [] };
  const images = [], remaining = [];
  for (const line of question.slice(index + marker.length).split("\n")) {
    const match = line.match(/^- (.+) \(image\/[^,]+, [^)]+\): .*\/\.control-room\/attachments\/([0-9a-f]{32}-[A-Za-z0-9._ -]+)$/);
    if (match) images.push({ name: match[1], src: `/api/attachments/${workspaceId}/image?name=${encodeURIComponent(match[2])}` });
    else if (line && !/^\[attached image: image\/[^\]]+\]$/.test(line)) remaining.push(line);
  }
  if (!images.length) return { text: question, images };
  const text = question.slice(0, index).trimEnd() + (remaining.length ? `\n\n${marker}${remaining.join("\n")}` : "");
  return { text, images };
}

function nativeImageRow(images) {
  const row = document.createElement("div");
  row.className = "sent-images";
  for (const { name, src } of images) {
    const button = document.createElement("button");
    button.type = "button";
    button.title = `View ${name}`;
    const image = new Image();
    image.alt = name;
    image.loading = "lazy";
    image.onerror = () => {
      button.disabled = true;
      button.textContent = `${name} · preview unavailable`;
    };
    image.src = src;
    button.append(image);
    button.onclick = () => {
      const dialog = document.createElement("dialog");
      dialog.className = "sent-image-preview";
      dialog.setAttribute("aria-label", name);
      const full = new Image();
      full.alt = name;
      full.src = src;
      const close = document.createElement("button");
      close.textContent = "Close";
      close.type = "button";
      dialog.append(close, full);
      dialog.onclick = () => dialog.close();
      dialog.onclose = () => dialog.remove();
      document.body.append(dialog);
      dialog.showModal();
    };
    row.append(button);
  }
  return row;
}

function addNativeTurn(turn) {
  const history = element("native-history");
  if (turn.steered !== undefined) {
    history.append(block("You · steered into the running turn", turn.steered, "chat-message user steered", "div", { markdown: true }));
    return;
  }
  if (turn.question !== undefined) {
    const { text, images } = nativeImageMessage(turn.question ?? "", nativeView?.workspaceId);
    const userBlock = block("You", text, "chat-message user", "div", { markdown: true });
    if (images.length) userBlock.querySelector("h3").after(nativeImageRow(images));
    appendChatTime(userBlock, turn.created, userBlock.querySelector("h3"));
    history.append(userBlock);
  }
  const runtime = runtimeOptions.find(({ id }) => id === nativeView?.runtimeId)?.name || "Agent";
  const source = turn.core === "codex-native" ? "Codex" : turn.core || runtime;
  const answer = document.createElement("div");
  answer.className = "chat-message assistant";
  const heading = document.createElement("h3");
  heading.textContent = recordedSpeaker(turn.provenance) || turn.speaker || source;
  answer.append(heading);
  appendChatTime(answer, turn.created, heading);
  // Interleave the answer with the steers at the positions they landed: each
  // answer slice is its own markdown segment so a steer line can sit between.
  for (const piece of steerPieces(turn)) {
    if (piece.kind === "steer") {
      const steer = document.createElement("p");
      steer.className = "steer-note";
      steer.textContent = `↳ You steered: ${piece.text}`;
      answer.append(steer);
      continue;
    }
    const segment = document.createElement("div");
    segment.className = "memory-text markdown-body answer-segment";
    const marker = "[MYCELIUM_CHECKPOINT]\nObjective:";
    const at = piece.text.lastIndexOf(marker);
    if (at >= 0) {
      const payload = piece.text.slice(at);
      const split = payload.lastIndexOf("\nWaiting for your reply:\n");
      const details = document.createElement("details");
      const title = document.createElement("summary");
      title.textContent = "Checkpoint details";
      const pre = document.createElement("pre");
      pre.style.whiteSpace = "pre-wrap";
      pre.textContent = split < 0 ? payload : payload.slice(0, split);
      details.append(title, pre);
      const prior = document.createElement("div");
      prior.className = "memory-text markdown-body";
      if (window.Markdown) window.Markdown.renderInto(prior, piece.text.slice(0, at));
      else prior.textContent = piece.text.slice(0, at);
      answer.append(prior, details);
      piece.text = split < 0 ? "" : "**Waiting for your reply:**\n\n" + payload.slice(split + "\nWaiting for your reply:\n".length);
    }
    if (window.Markdown) window.Markdown.renderInto(segment, piece.text);
    else segment.textContent = piece.text;
    answer.append(segment);
  }
  if (turn.error) {
    const error = document.createElement("p");
    error.className = "error";
    error.textContent = turn.error;
    answer.append(error);
  }
  if (turn.evidence?.length) {
    const source = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = `Memories consulted (${turn.evidence.length})`;
    source.append(summary, ...turn.evidence.map((id) => memoryInspector(activeView, id, { includeText: true })));
    answer.append(source);
  }
  const provenance = provenanceDetails(turn.provenance);
  if (provenance) answer.append(provenance);
  history.append(answer);
}

function showNativeActivity(event) {
  const label = event.type === "diff" ? (event.truncated ? "Diff excerpt" : "Diff") : `${event.name || "Tool"}${event.status ? ` · ${event.status}` : ""}`;
  const item = block(label, nativeDetail(event.text || event.detail), "activity-entry", "li");
  const when = event.ts ? new Date(event.ts) : new Date();
  const stamp = document.createElement("time");
  stamp.className = "activity-time";
  stamp.dateTime = Number.isNaN(when.getTime()) ? "" : when.toISOString();
  stamp.textContent = Number.isNaN(when.getTime()) ? "" : when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  item.prepend(stamp);
  if (event.type === "diff") item.lastElementChild.classList.add("diff-text");
  element("native-activity").append(item);
}

function renderActivityStrip(state) {
  const strip = element("native-activity-strip");
  if (!strip) return;
  const running = turnRunning(state);
  const tools = state.turnTools || 0;
  const memories = state.turnMemories || 0;
  const status = (element("native-status")?.textContent || "").trim();
  strip.hidden = !(running || tools || memories || status);
  strip.classList.toggle("is-running", running);
  show("native-strip-tools", String(tools));
  show("native-strip-memories", String(memories));
  show("native-strip-in", state.turnIn == null ? "—" : formatNativeCount(state.turnIn));
  show("native-strip-out", state.turnOut == null ? "—" : formatNativeCount(state.turnOut));
  const tokenItem = element("native-strip-tokens");
  if (tokenItem) {
    tokenItem.hidden = false;
    tokenItem.title = "Tokens this turn · — means the runtime has not reported a count";
  }
  const contextItem = element("native-strip-context");
  if (contextItem) {
    const used = state.contextUsed || 0;
    const size = state.contextSize || 0;
    const hasContext = Boolean(used || size);
    contextItem.hidden = !hasContext;
    if (hasContext) {
      show("native-strip-context-used", formatNativeCount(used));
      show("native-strip-context-size", size ? formatNativeCount(size) : "unknown");
      const percent = size ? Math.round((used / size) * 100) : null;
      show("native-strip-percent", percent === null ? "" : `(${percent}%)`);
      contextItem.title = size
        ? `Context window: ${used.toLocaleString()} / ${size.toLocaleString()} tokens (${percent}%)`
        : `Context window: ${used.toLocaleString()} tokens used`;
      contextItem.classList.toggle("is-hot", percent !== null && percent >= 85);
    }
  }
  show("native-strip-last", running ? (state.turnLast || "starting…") : "");
}

function addApproval(view, state, approval) {
  const item = block(`Approval required · ${approval.kind || "Agent action"}`, nativeDetail(approval.detail), "approval-entry");
  item.dataset.requestId = approval.requestId;
  const actions = document.createElement("div");
  actions.className = "actions";
  for (const [decision, label] of [["approve", "Approve once"], ["approve-always", "Approve always"], ["decline", "Decline"]]) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.disabled = Boolean(approval.deciding);
    button.addEventListener("click", async () => {
      if (view !== nativeView || approval.deciding || !state.approvals.has(approval.requestId)) return;
      approval.deciding = true;
      for (const action of actions.children) action.disabled = true;
      state.error = "";
      refreshNativeControls(state);
      try {
        if (decision === "approve-always") await window.setYolo?.(true);
        await request(`${view.base}/${encodeURIComponent(state.sessionId)}/decide`, {
          body: { requestId: approval.requestId, decision: decision === "decline" ? "decline" : "approve" },
        });
        state.approvals.delete(approval.requestId);
        if (nativeView?.key === view.key && currentConversation() === state) removeApproval(approval.requestId);
      } catch (error) {
        approval.deciding = false;
        state.error = error.message;
        if (nativeView?.key === view.key && currentConversation() === state) {
          renderApprovals(state);
          refreshNativeControls(state);
        }
      }
    });
    actions.append(button);
  }
  item.append(actions);
  element("native-approvals").append(item);
}

function removeApproval(id) {
  for (const item of element("native-approvals").children) {
    if (item.dataset.requestId === String(id)) {
      item.remove();
      break;
    }
  }
}

function applyNativeEvent(view, state, event) {
  switch (event.type) {
    case "rollover": {
      if (event.stage === "awaiting_user" && event.turnId === state.sessionId) {
        state.awaitingUser = true;
        cancelRollover(view);
        break;
      }
      if (event.stage === "continued" && event.turnId === state.sessionId) {
        adoptContinued(view, state, event.sessionId);
        break;
      }
      const job = view.rolloverJob;
      if (!job || job.turnId !== state.sessionId || view !== nativeView) break;
      if (job.checkpoint || job.waiting || (event.stage !== "checkpoint" && event.turnId && event.turnId !== job.turnId)) break;
      if (event.stage === "requested" || event.stage === "accepted") {
        if (job.ripcord === "accepted") break;
        job.ripcord = event.stage;
        rolloverStatus(event.stage === "accepted" ? "Checkpoint request accepted. Waiting for the runtime to stop…"
          : "Checkpoint requested. Waiting for the agent…");
      } else if (event.stage === "failed") {
        job.ripcord = null;
        rolloverStatus(event.message || "Checkpoint request failed.");
      } else if (event.stage === "offered" && !job.ripcord) {
        const tier = Math.min(3, Math.floor(4 * event.used / event.size));
        const next = tier === 3 ? "Safety buffer · checkpoint requested" : `Next decision at ${Math.ceil((tier + 1) * event.size / 4).toLocaleString()}`;
        rolloverStatus(`Context ${event.used} / ${event.size} · ${next}`);
      } else if (event.stage === "checkpoint") {
        if (event.turnId !== job.turnId) {
          cancelRollover(view);
          state.error = "Continuation stopped: checkpoint turn mismatch.";
          break;
        }
        job.checkpoint = true;
        rolloverStatus("Checkpoint received. Waiting for the turn to finish…");
      }
      break;
    }
    case "warning":
      rolloverStatus(event.message || "The agent turn timed out.");
      break;
    case "phase":
      state.phase = event.phase === "thinking" ? "Thinking…" : "Working…";
      break;
    case "message": {
      state.phase = "Writing…";
      if (state.replayAnswer === false) break;
      // A mid-turn steer can be queued as a trailing { steered } turn; the
      // running answer always belongs to the last non-steer turn.
      const turn = [...state.turns].reverse().find(({ steered }) => steered === undefined);
      if (!turn) break;
      turn.answer = (turn.answer ?? "") + event.text;
      showLatestAnswer(turn);
      break;
    }
    case "status":
      state.status = event.status;
      break;
    case "error":
      cancelRollover(view);
      state.error = event.message;
      break;
    case "tool":
    case "diff":
      state.events.push(event);
      showNativeActivity(event);
      if (event.type === "tool") {
        if (event.id && !state.seenToolIds.has(event.id)) {
          state.seenToolIds.add(event.id);
          state.turnTools += 1;
        }
        if (event.category === "memory" && event.id && !state.seenMemoryIds.has(event.id)) {
          state.seenMemoryIds.add(event.id);
          state.turnMemories += 1;
        }
        state.phase = ["completed", "failed", "cancelled"].includes(event.status) ? "Working…"
          : event.category === "memory" ? "Consulting Mycelium…" : "Using a tool…";
        if (event.name) state.turnLast = event.name;
      }
      renderActivityStrip(state);
      break;
    case "approval": {
      if (!state.approvals.has(event.requestId)) {
        state.approvals.set(event.requestId, event);
        addApproval(view, state, event);
      }
      break;
    }
    case "steer":
      state.turnLast = event.status === "sent" ? "steered a message" : `steer: ${event.status}`;
      renderActivityStrip(state);
      break;
    case "usage":
      if (event.input !== undefined) state.turnIn = event.input || 0;
      if (event.output !== undefined) state.turnOut = event.output || 0;
      if (event.context_used !== undefined) state.contextUsed = event.context_used || 0;
      if (event.context_size !== undefined) state.contextSize = event.context_size || 0;
      renderActivityStrip(state);
      break;
    case "capture":
      if (event.state === "failed") cancelRollover(view);
      state.capture = event.state === "failed"
        ? (event.message || "Agent memory capture failed.")
        : "Memory capture queued. Check the saved transcript in ChatGPT & history for the result.";
      break;
    case "approvalResolved":
      state.approvals.delete(event.requestId);
      removeApproval(event.requestId);
      break;
  }
}

function showLatestAnswer(turn) {
  const history = element("chat-history");
  const nearEnd = nearChatEnd(history);
  // Patch the trailing answer segment of the running turn (the text after the
  // last steer) instead of re-rendering the whole transcript on every chunk.
  const segments = element("native-history").querySelectorAll(".chat-message.assistant .answer-segment");
  const content = segments[segments.length - 1];
  if (content) {
    const text = latestAnswerTail(turn);
    if (content.classList.contains("markdown-body") && window.Markdown) window.Markdown.renderInto(content, text);
    else content.textContent = text;
  }
  if (nearEnd) history.scrollTop = history.scrollHeight;
}

async function pollNative(view) {
  if (view !== nativeView || view.polling || view.timer) return;
  const state = currentConversation();
  if (!state.sessionId || terminalStatuses.has(state.status)) return;
  const sessionId = state.sessionId;
  view.polling = true;
  let delay = 420;
  try {
    const result = await request(`${view.base}/${encodeURIComponent(state.sessionId)}/events?after=${state.cursor}`, {
      signal: view.controller.signal,
    });
    if (view !== nativeView || currentConversation() !== state || state.sessionId !== sessionId) return;
    if (state.pollError) {
      if (state.error === state.pollError) state.error = "";
      state.pollError = "";
    }
    // Missing early activity does not invalidate a host-verified checkpoint.
    if (result.truncated) state.eventsTruncated = true;
    // A restored view has no /start job. Reattach before processing checkpoint
    // events, including when the host is still preparing the next session.
    state.restartEnabled = Boolean(result.restartEnabled);
    if (result.rolloverEnabled) trackRollover(view, state);
    for (const event of result.events) {
      applyNativeEvent(view, state, event);
      // continued switched sessions. This batch's cursor and terminal status
      // belong exclusively to the predecessor.
      if (state.sessionId !== sessionId) return;
    }
    if (result.continuation?.sessionId) return adoptContinued(view, state, result.continuation.sessionId);
    if (["waiting", "starting"].includes(result.continuation?.state) && view.rolloverJob) {
      view.rolloverJob.checkpoint = true;
    }
    state.cursor = result.cursor;
    state.status = result.status;
    state.executionMode = result.executionMode;
    if (terminalStatuses.has(state.status)) {
      if (!state.completedMs && state.startedAt) {
        state.completedMs = Math.max(0, Date.now() - state.startedAt);
      }
      state.approvals.clear();
      element("native-approvals").replaceChildren();
      reconcileNativeTranscript(view, state, sessionId);
      finishRollover(view, state);
      dispatchQueuedTurn(view, state);
    }
    refreshNativeControls(state);
  } catch (error) {
    if (view !== nativeView || currentConversation() !== state || state.sessionId !== sessionId) return;
    const missing = error.status === 404 || (error.status === 400 && [
      "Unknown turn for this conversation.",
    ].includes(error.serverMessage || error.message));
    if (missing) {
      cancelRollover(view);
      state.sessionId = null;
      state.status = "";
      state.cursor = 0;
      state.approvals.clear();
      if (state.turns.at(-1)?.question === undefined) state.turns.pop();
      state.error = "";
      state.pollError = "";
      state.needsTranscript = Boolean(state.conversationId);
      storeNativeState(view.key, state);
      renderNativeScope();
      loadNativeHistory(view);
      return;
    }
    state.pollError = state.error = error.message;
    refreshNativeControls(state);
    delay = 1800;
  } finally {
    view.polling = false;
    if (view === nativeView && state.sessionId !== sessionId) {
      pollNative(view);
    } else if (view === nativeView && state.sessionId && !terminalStatuses.has(state.status)) {
      view.timer = setTimeout(() => {
        view.timer = null;
        pollNative(view);
      }, delay);
    }
  }
}

element("native-conversations").addEventListener("change", (event) => {
  const view = nativeView;
  const conversationId = event.target.value;
  if (!view || currentConversation()?.starting) return;
  if (!conversationId) {
    event.target.value = currentConversation()?.conversationId || "";
    return;
  }
  selectNativeConversation(view, conversationId);
});

function nativeDraftKey(view, conversationId) {
  return JSON.stringify([view.key, conversationId]);
}

element("native-new").addEventListener("click", () => {
  const state = currentConversation();
  if (!state || turnRunning(state)) return;
  cancelRollover();
  const fresh = newConversationState();
  const draftKey = nativeDraftKey(nativeView, null);
  fresh.draft = savedNativeDrafts.get(draftKey) || "";
  savedNativeDrafts.delete(draftKey);
  nativeStates.set(nativeView.key, fresh);
  storeNativeState(nativeView.key, fresh);
  renderNativeScope();
  element("native-question").focus();
});

element("native-question").addEventListener("input", (event) => {
  const state = currentConversation();
  if (state) state.draft = event.target.value;
});

element("native-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const view = nativeView;
  const state = currentConversation();
  const question = element("native-question").value;
  if (!state || state.needsTranscript || !view.available) return;
  if (!question.trim() && !nativeAttachments.items.length) {
    state.error = "Enter a message.";
    refreshNativeControls(state);
    element("native-question").focus();
    return;
  }
  if (state.sending || state.starting) return;
  if (view.rolloverJob?.waiting) cancelRollover(view);
  const batch = nativeAttachments.items.slice();
  if (turnRunning(state) && !batch.length && event.submitter?.id !== "native-queue") {
    state.sending = true;
    try {
      await steerNativeTurn(view, state, question);
    } finally {
      state.sending = false;
      if (view === nativeView) refreshNativeControls(state);
    }
    return;
  }
  const context = element("native-context-kind");
  let editorContext;
  if (view.workspaceId && nativeMode === "files-view" && context.value !== "none") {
    try {
      editorContext = currentEditorContext(view.workspaceId, context.value);
    } catch (error) {
      state.error = error.message;
      refreshNativeControls(state);
      context.focus();
      return;
    }
  }
  state.sending = true;
  refreshNativeControls(state);
  try {
    const { note, error } = await nativeAttachments.resolve(view.workspaceId, batch);
    if (view !== nativeView || currentConversation() !== state) return;
    if (error) {
      state.error = error;
      return;
    }
    if (new TextEncoder().encode(question + note).length > 4 * 1024 * 1024) {
      state.error = "Message and encoded attachments exceed 4 MiB. Send fewer files at once.";
      return;
    }
    const entry = { question, editorContext, attachmentNote: note };
    if (turnRunning(state)) {
      state.queued.push(entry);
      state.draft = element("native-question").value = "";
      state.error = "";
    } else if (!await startNativeTurn(view, state, question, entry)) {
      return;
    }
    for (const item of batch) nativeAttachments.removeItem(item.id);
  } finally {
    state.sending = false;
    if (view === nativeView && currentConversation() === state) refreshNativeControls(state);
  }
});

async function startNativeTurn(view, previous, question, { editorContext, fresh = false, attachmentNote = "", queued = false } = {}) {
  cancelRollover(view);
  let state = previous;
  previous.starting = true;
  previous.error = "";
  if (!fresh) previous.capture = "";
  resetTurnActivity(previous);
  refreshNativeControls(previous);
  try {
    const route = nativeMemoryRoute(view);
    const valid = () => nativeView === view && currentConversation() === previous
      && (mode === "files-view" || (mode === "chat-workbench" && workbenchAgent === "codex"));
    window.showMemoryNotice(route);
    if (!valid()) return;
    if (!queued) element("native-context-kind").value = "none";
    cancelRollover(view);
    const rollover = Boolean(view.rollover && view.supportsRollover);
    const binding = bindingBody(view);
    const job = rollover && mode === "files-view"
      ? { controller: new AbortController() } : null;
    view.rolloverJob = job;
    const { conversationId, sessionId } = await request(`${view.base}/start`, {
      body: {
        ...binding, rollover,
        conversationId: fresh ? undefined : previous.conversationId || undefined,
        editorContext,
        question: attachmentNote ? question + attachmentNote : question,
      },
    });
    if (job && conversationId && sessionId) Object.assign(job, { conversationId, turnId: sessionId });
    if (fresh) {
      if (previous.draft) savedNativeDrafts.set(nativeDraftKey(view, previous.conversationId), previous.draft);
      state = newConversationState();
      nativeStates.set(view.key, state);
    }
    state.conversationId = conversationId;
    state.sessionId = sessionId;
    storeNativeState(view.key, state);
    state.awaitingUser = false;
    state.status = "queued";
    state.cursor = 0;
    state.replayAnswer = true;
    if (!queued) state.draft = "";
    savedNativeDrafts.delete(nativeDraftKey(view, conversationId));
    state.startedAt = Date.now();
    const displayNote = view.workspaceId ? displayAttachmentNote(attachmentNote) : "";
    state.turns.push({ question: question + displayNote, answer: "", speaker: view.mindName, created: new Date(state.startedAt).toISOString() });
    return true;
  } catch (error) {
    cancelRollover(view);
    if (error.status === 404) {
      window.clearStaleWorkspace?.();
      state.error = "That workspace is no longer available. Choose a workspace to continue.";
    } else {
      state.error = error.message;
    }
  } finally {
    previous.starting = false;
    if (nativeView?.key === view.key && currentConversation() === state) {
      renderNativeScope();
      pollNative(nativeView);
      loadNativeHistory(nativeView);
    }
  }
}

element("native-stop").addEventListener("click", async () => {
  const view = nativeView;
  const state = currentConversation();
  if (!state?.sessionId || state.starting || state.stopping || !turnRunning(state)) return;
  cancelRollover(view);
  state.stopping = true;
  state.error = "";
  refreshNativeControls(state);
  try {
    await request(`${view.base}/${encodeURIComponent(state.sessionId)}/cancel`, { body: {} });
    if (!terminalStatuses.has(state.status)) state.status = "cancelling";
  } catch (error) {
    state.error = error.message;
  } finally {
    state.stopping = false;
    if (nativeView?.key === view.key && currentConversation() === state) refreshNativeControls(state);
  }
});

document.addEventListener("mycelium-change", changeNativeScope);
document.addEventListener("mycelium-identity-change", changeNativeScope);
document.addEventListener("openai-providers-change", () => {
  loadNativeRuntimes(undefined, { refresh: true });
});
document.addEventListener("core-preset-ready", () => {
  renderNativeProviderControls();
  changeNativeScope();
});
// A personal IDE follows Mercury's saved selection. Never detach a running
// conversation if the host refreshes its default while a turn is active.
document.addEventListener("agentic-core-change", () => {
  if (nativeMode !== "files-view" || !window.personalDashboard?.isPersonal?.()) return;
  const state = currentConversation();
  if (state && turnRunning(state)) return;
  renderNativeProviderControls();
  changeNativeScope();
});
document.addEventListener("core-preset-change", (event) => {
  if (event.detail.surface !== nativeMode) return;
  renderNativeProviderControls();
  changeNativeScope();
});
document.addEventListener("editor-file-change", () => {
  element("native-context-kind").value = "none";
});
document.addEventListener("workspace-change", () => {
  if (nativeMode === "files-view") changeNativeScope();
});
document.addEventListener("mode-change", () => {
  if (mode !== "files-view") cancelRollover();
  if (!["files-view", "chat-workbench"].includes(mode) || nativeMode === mode) return;
  nativeMode = mode;
  renderNativeProviderControls();
  changeNativeScope();
});
document.addEventListener("chatgpt-auth-change", loadNativePlanModels);

// The host records new work and delegated conversations while a turn is running, so
// discovery and the active-task count are re-read on a slow timer instead of waiting
// for a manual reload. A hidden tab does not poll.
element("active-tasks-open").addEventListener("click", openActiveTasks);
element("active-tasks-close").addEventListener("click", closeActiveTasks);
element("active-tasks-panel").addEventListener("close", () => element("active-tasks-open").setAttribute("aria-expanded", "false"));

function refreshNativeFeeds() {
  if (document.hidden || !activeView?.id) return;
  if (mode !== "files-view" && mode !== "chat-workbench") return;
  loadActiveTasks();
  if (nativeView?.runtimeId) loadNativeHistory(nativeView);
}
setInterval(refreshNativeFeeds, 10000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshNativeFeeds();
});
function selectManualNativeRoute(runtimeId, model) {
  if (!runtimeId) return;
  const scope = nativeView;
  const serial = ++runtimeSelection;
  const surface = nativeMode;
  const stillCurrent = () => nativeView === scope && runtimeSelection === serial && nativeMode === surface
    && (mode === "files-view" || (mode === "chat-workbench" && workbenchAgent === "codex"));
  const route = { runtimeId, provider: model ? "chatgpt-plan" : "configured" };
  renderNativeProviderControls();
  show("native-error");
  window.showMemoryNotice(route);
  if (!stillCurrent()) return;
  window.clearCorePreset?.(surface);
  runtimeChoices[surface] = runtimeId;
  modelChoices[surface] = model;
  try {
    sessionStorage.setItem(`control-room.runtime.${surface}`, runtimeId);
  } catch {
    // Keep the selection in this page.
  }
  renderNativeProviderControls();
  changeNativeScope();
}

element("native-runtime").addEventListener("change", (event) => {
  selectManualNativeRoute(event.target.value, "");
});
element("native-plan-model").addEventListener("change", (event) => {
  selectManualNativeRoute(element("native-runtime").value, event.target.value);
});
const nativeChatScroll = element("chat-history");
const nativeLatest = element("native-latest");
function nearChatEnd(view) {
  return view.scrollHeight - view.scrollTop - view.clientHeight < 36;
}
function updateLatestButton() {
  nativeLatest.hidden = nearChatEnd(nativeChatScroll);
}
nativeChatScroll.addEventListener("scroll", updateLatestButton, { passive: true });
const chatSizeObserver = new ResizeObserver(updateLatestButton);
chatSizeObserver.observe(nativeChatScroll);
for (const child of nativeChatScroll.children) chatSizeObserver.observe(child);
nativeLatest.addEventListener("click", () => {
  nativeChatScroll.scrollTop = nativeChatScroll.scrollHeight;
  updateLatestButton();
});

element("native-question").addEventListener("keydown", (event) => {
  if (event.isComposing || event.keyCode === 229) return;
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
    event.preventDefault();
    const queue = element("native-queue");
    const button = !queue.hidden && (event.shiftKey || nativeAttachments.items.length) ? queue : element("native-send");
    if (!event.repeat && !button.disabled) element("native-form").requestSubmit(button);
  }
});
element("runtime-rescan").addEventListener("click", () => loadNativeRuntimes());
element("runtime-register").addEventListener("submit", (event) => {
  event.preventDefault();
  const name = element("runtime-name").value.trim();
  const command = element("runtime-command").value.trim();
  if (!name || !command) {
    show("runtime-settings-error", "Enter a name and executable.");
    return;
  }
  const args = element("runtime-args").value.split(/\r?\n/).filter((argument) => argument.length > 0);
  loadNativeRuntimes({ name, command, args });
});
function renderYolo(enabled) {
  element("native-yolo").setAttribute("aria-pressed", String(enabled));
  element("native-yolo-label").textContent = `Auto-approve: ${enabled ? "on" : "off"}`;
}

window.setYolo = async (enabled) => {
  const settings = await request("/api/agent-settings", { body: { yolo: enabled } });
  renderYolo(settings.yolo);
  return settings.yolo;
};

element("native-yolo").addEventListener("click", () => {
  window.setYolo(element("native-yolo").getAttribute("aria-pressed") !== "true").catch(() => {});
});

const sandboxButton = element("native-sandbox");
const sandboxLabel = element("native-sandbox-label");
function renderAgentSettings(settings) {
  renderYolo(settings.yolo);
  sandboxButton.setAttribute("aria-pressed", String(settings.sandbox));
  sandboxLabel.textContent = settings.sandbox ? "IDE sandbox: on" : "IDE sandbox: off";
  sandboxButton.disabled = false;
}

sandboxButton.addEventListener("click", async () => {
  const sandbox = sandboxButton.getAttribute("aria-pressed") !== "true";
  sandboxButton.disabled = true;
  try {
    renderAgentSettings(await request("/api/agent-settings", { body: { sandbox } }));
  } catch (error) {
    sandboxLabel.textContent = "IDE sandbox: unknown";
    show("native-error", error.message);
    request("/api/agent-settings").then(renderAgentSettings).catch(() => {});
  }
});

request("/api/agent-settings").then(renderAgentSettings).catch(() => {
  sandboxLabel.textContent = "IDE sandbox: unknown";
});

const activityExpandKey = "control-room.activity-expand";
function applyActivityExpand(on) {
  element("native-activity").classList.toggle("show-detail", on);
  const box = element("native-activity-expand");
  if (box) box.checked = on;
}
element("native-activity-expand").addEventListener("click", (event) => event.stopPropagation());
element("native-activity-expand").addEventListener("change", (event) => {
  applyActivityExpand(event.target.checked);
  try { localStorage.setItem(activityExpandKey, event.target.checked ? "1" : ""); } catch { /* preference only */ }
});
try { applyActivityExpand(localStorage.getItem(activityExpandKey) === "1"); } catch { applyActivityExpand(false); }

renderNativeProviderControls();
loadNativeRuntimes();
changeNativeScope();

"use strict";

// A personal host embeds simple chat and uses Mercury's saved conversation
// and local selections. Standard hosts keep the floating card workbench.
(() => {
  const SCOPE_ORDER = ["conversation", "local"];
  const SCOPE_SELECT_ID = { conversation: "core-select-conversation", local: "core-select-local" };
  // Mercury persists the two selections independently.
  const SCOPE_SELECT_LABELS = { conversation: "Chat core", local: "Agentic core" };
  // Context-menu labels name the action, not the field.
  const SCOPE_MENU_LABELS = { conversation: "Set as chat core", local: "Set as agentic core" };
  // Controls removed on the personal dashboard: it is one fixed mind with
  // host-managed cores, so mind/core/provider lifecycle stays out of reach.
  const PERSONAL_HIDDEN_IDS = [
    "btn-new-core",
    "btn-new-mind",
    "btn-manage-core-cards",
    "core-preset-settings",
    "core-preset-form",
    "mind-add-dialog",
    "mind-anomalies-dialog",
    "mind-restore-dialog",
    "openai-provider-form",
    "provider-template-form",
  ];

  let hostMode = "standard";
  let coresPayload = null;
  let coreCardMenuElement = null;
  let dismissWired = false;
  // Mercury owns the IDE's Agentic (local) core. The host publishes the one core
  // it would run (GET /api/agentic-core) so the dashboard can name it instead of
  // offering a selector. "unknown" means it has not been read yet.
  const AGENTIC_CORE_URL = "/api/agentic-core";
  let agentic = { state: "unknown", reason: null, core: null };
  // Name of the core a live task is bound to, or null when none is active.
  let runningCore = null;

  const element = (id) => document.getElementById(id);

  function isPersonal() {
    return hostMode === "personal";
  }

  async function loadHostMode() {
    try {
      const response = await fetch("/api/host-mode", { cache: "no-store" });
      const data = await response.json().catch(() => null);
      hostMode = data && data.mode === "personal" ? "personal" : "standard";
    } catch {
      hostMode = "standard";
    }
    return hostMode;
  }

  // Toggle the personal-dashboard marker and every control requirement 4
  // removes. The marker lets CSS hide the pieces rendered later (the card
  // wizard dialog, provider row buttons, mind switch actions) without the
  // personal layer reaching into them here.
  function applyPersonalMode() {
    const personal = isPersonal();
    document.body.classList.toggle("personal-dashboard", personal);
    for (const id of PERSONAL_HIDDEN_IDS) {
      const control = element(id);
      if (control) control.hidden = personal;
    }
    const selects = element("core-selects");
    if (selects) selects.hidden = !personal;
    element("ide-agentic-controls").hidden = !personal;
    if (personal) {
      element("workbench-view").hidden = true;
      element("agent-list").replaceChildren();
      element("chat-workbench").append(element("simple-chat-view"));
      element("simple-chat-conversations").hidden = true;
      element("simple-chat-saved").hidden = false;
    }
    return personal;
  }

  function openDashboardChat() {
    if (!isPersonal() || !coresPayload || !window.openSimpleChat) return;
    const { cards, selected_id: selectedId } = coreScopeData(coresPayload, "conversation");
    const card = cards.find((entry) => entry.id === selectedId);
    if (!card) showCoreError("Choose an available chat core.");
    return window.openSimpleChat(card || null);
  }

  // ---- Chat and IDE core selects -------------------------------------------------

  function coreScopeData(cores, scope) {
    return cores?.scopes?.[scope] || { cards: [], selected_id: "" };
  }

  function populateCoreSelect(select, scope, cores = coresPayload) {
    const { cards, selected_id: selectedId } = coreScopeData(cores, scope);
    const options = cards.map((card) => {
      const option = document.createElement("option");
      option.value = card.id;
      option.textContent = card.name;
      const detail = [card.model, card.provider].filter(Boolean).join(" · ");
      if (detail) option.title = detail;
      return option;
    });
    select.replaceChildren(...options);
    const chosen = cards.some((card) => card.id === selectedId) ? selectedId : "";
    if (!chosen) {
      const prompt = document.createElement("option");
      prompt.value = "";
      prompt.textContent = "Choose a core";
      prompt.disabled = true;
      select.append(prompt);
    }
    select.value = chosen;
    return chosen;
  }

  function renderCoreSelects(cores = coresPayload) {
    if (!isPersonal() || !cores) return;
    for (const scope of SCOPE_ORDER) {
      const select = element(SCOPE_SELECT_ID[scope]);
      if (select) populateCoreSelect(select, scope, cores);
    }
  }

  function showCoreError(message = "", scope = "conversation") {
    const note = element(scope === "local" ? "agentic-select-error" : "core-select-error");
    if (!note) return;
    note.textContent = message;
    note.hidden = !message;
  }

  // Mercury refuses as {"error": {"message": …}}; the host's own bridge answers
  // with a plain string. Reduce either to one readable line so a structured
  // refusal never renders as "[object Object]" in the titlebar note.
  function errorMessage(payload, fallback) {
    const error = payload?.error;
    if (typeof error === "string" && error) return error;
    if (error && typeof error.message === "string" && error.message) return error.message;
    return fallback;
  }

  // ---- Agentic (IDE) core --------------------------------------------------

  function agenticState() {
    return agentic;
  }

  // The registry id of the core a new IDE turn would use, or "" when the host
  // reports none. presets.js matches it against the card catalog it already has.
  function agenticCoreId() {
    return agentic.state === "ready" ? agentic.core?.id || "" : "";
  }

  function setAgentic(next) {
    agentic = { state: next?.state || "unknown", reason: next?.reason || null, core: next?.core || null };
    renderAgenticReadout();
    if (typeof document.dispatchEvent === "function" && typeof CustomEvent === "function") {
      document.dispatchEvent(new CustomEvent("agentic-core-change"));
    }
  }

  // Read-only text alongside the IDE selector: the core a live task is
  // bound to, else the Agentic core a new turn would use, else why neither is
  // available. The failure state is styled, never silently blank.
  function renderAgenticReadout(readout = element("ide-core-readout")) {
    if (!readout) return;
    readout.classList.toggle("is-bound", Boolean(runningCore));
    readout.textContent = runningCore
      || (agentic.state === "ready" ? agentic.core?.name : "")
      || agentic.reason || "";
    readout.classList?.toggle?.("is-error", !runningCore && agentic.state !== "ready" && agentic.state !== "unknown");
  }

  function setRunningCore(name) {
    if (name === runningCore) return;
    runningCore = name || null;
    renderAgenticReadout();
  }

  // Ask the host which core a new IDE turn would run. Mercury unreachable or the
  // selection gone is "unavailable" with the host's reason: there is no local
  // fallback, so the dashboard must be able to say the IDE agent cannot start.
  async function refreshAgenticCore() {
    if (!isPersonal()) return agentic;
    try {
      const response = await fetch(AGENTIC_CORE_URL, { cache: "no-store" });
      const data = await response.json().catch(() => null);
      if (!response.ok || !data) throw new Error(errorMessage(data, `Agentic core unavailable (HTTP ${response.status}).`));
      setAgentic(data);
    } catch (error) {
      setAgentic({ state: "unavailable", reason: error.message, core: null });
    }
    return agentic;
  }

  async function loadCores() {
    showCoreError();
    try {
      const response = await fetch("/api/mercury-settings/cores", { cache: "no-store" });
      const data = await response.json().catch(() => null);
      if (!response.ok || !data) throw new Error(errorMessage(data, `Core settings unavailable (HTTP ${response.status}).`));
      coresPayload = data;
      renderCoreSelects();
      void openDashboardChat();
      return data;
    } catch (error) {
      showCoreError(error.message);
      showCoreError(error.message, "local");
      if (!coresPayload) window.openSimpleChat?.(null);
      return null;
    }
  }

  async function selectCore(scope, coreId) {
    const response = await fetch("/api/mercury-settings/select", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope, coreId }),
    });
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      const error = new Error(errorMessage(data, `Could not set ${SCOPE_SELECT_LABELS[scope] || scope} (HTTP ${response.status}).`));
      error.status = response.status;
      throw error;
    }
    if (coresPayload?.scopes?.[scope]) coresPayload.scopes[scope].selected_id = coreId;
    return data;
  }

  // A user change against a core select. On failure the control snaps back to
  // the core that was live before the attempt and the error is shown.
  async function changeCoreSelection(scope) {
    const select = element(SCOPE_SELECT_ID[scope]);
    if (!select) return;
    const previous = coreScopeData(coresPayload, scope).selected_id || "";
    const coreId = select.value;
    showCoreError("", scope);
    select.disabled = true;
    if (scope === "conversation") window.setChatSwitching?.(true);
    try {
      await selectCore(scope, coreId);
      if (scope === "conversation") await openDashboardChat();
      else await refreshAgenticCore();
    } catch (error) {
      select.value = previous;
      showCoreError(error.message, scope);
    } finally {
      if (scope === "conversation") window.setChatSwitching?.(false);
      select.disabled = false;
    }
  }

  function wireCoreSelects() {
    for (const scope of SCOPE_ORDER) {
      const select = element(SCOPE_SELECT_ID[scope]);
      if (!select || select.dataset?.personalWired === "1") continue;
      select.dataset.personalWired = "1";
      select.addEventListener("change", () => { void changeCoreSelection(scope); });
    }
  }

  // ---- Core-card context menu ----------------------------------------------

  // Eligibility and current state for one card come from the cached cores
  // payload: a card id present in a scope's list may be assigned to it, and it
  // is already current when it is that scope's selected_id.
  // Mercury lists a registry card that a scope cannot use (e.g. a subscription
  // card) under the scope's "excluded" rows with the operator-facing reason, so
  // a disabled menu item can name why instead of reading as a bare refusal.
  function scopeExclusion(cores, scope, cardId) {
    return (coreScopeData(cores, scope).excluded || []).find((entry) => entry.id === cardId) || null;
  }

  function coreCardMenuItems(cardId, cores = coresPayload) {
    return SCOPE_ORDER.map((scope) => {
      const data = coreScopeData(cores, scope);
      const eligible = (data.cards || []).some((card) => card.id === cardId);
      const current = eligible && data.selected_id === cardId;
      const reason = eligible ? "" : (scopeExclusion(cores, scope, cardId)?.reason || "");
      return {
        scope,
        label: SCOPE_MENU_LABELS[scope],
        eligible,
        current,
        reason,
        text: SCOPE_MENU_LABELS[scope] + (current ? " · current" : reason ? ` — ${reason}` : ""),
      };
    });
  }

  function closeCoreCardMenu() {
    if (coreCardMenuElement?.remove) coreCardMenuElement.remove();
    coreCardMenuElement = null;
  }

  async function chooseCoreCardScope(scope, cardId) {
    closeCoreCardMenu();
    try {
      await selectCore(scope, cardId);
      renderCoreSelects();
      await refreshAgenticCore();
    } catch (error) {
      showCoreError(error.message);
    }
  }

  // Replace presets.js's right-click-open-editor with a compact two-item scope
  // menu. Returns true when personal mode handled the gesture so the caller
  // skips the standard editor; false leaves the standard modal in charge.
  function openCoreCardMenu(event, cardId) {
    if (!isPersonal()) return false;
    closeCoreCardMenu();
    const menu = document.createElement("div");
    menu.className = "core-card-menu";
    menu.setAttribute("role", "menu");
    for (const item of coreCardMenuItems(cardId)) {
      const entry = document.createElement("button");
      entry.type = "button";
      entry.className = "core-card-menu-item";
      entry.setAttribute("role", "menuitem");
      entry.dataset.scope = item.scope;
      entry.textContent = (item.current ? "✓ " : "") + item.text;
      if (item.current) entry.setAttribute("aria-checked", "true");
      if (item.eligible) {
        entry.addEventListener("click", (clickEvent) => {
          clickEvent.preventDefault();
          void chooseCoreCardScope(item.scope, cardId);
        });
      } else {
        entry.setAttribute("aria-disabled", "true");
        entry.classList.add("is-disabled");
        if (item.reason) entry.title = item.reason;
        entry.disabled = true;
      }
      menu.append(entry);
    }
    menu.style.left = `${event?.clientX ?? 0}px`;
    menu.style.top = `${event?.clientY ?? 0}px`;
    document.body.append(menu);
    coreCardMenuElement = menu;
    return true;
  }

  function wireCoreCardMenuDismiss() {
    if (dismissWired || typeof document.addEventListener !== "function") return;
    dismissWired = true;
    document.addEventListener("mousedown", (event) => {
      if (coreCardMenuElement && !coreCardMenuElement.contains?.(event.target)) closeCoreCardMenu();
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeCoreCardMenu();
    });
  }

  // ---- Startup -------------------------------------------------------------

  async function startPersonalDashboard() {
    await loadHostMode();
    applyPersonalMode();
    if (!isPersonal()) return;
    wireCoreCardMenuDismiss();
    wireCoreSelects();
    await loadCores();
    await refreshAgenticCore();
  }

  window.personalDashboard = {
    start: startPersonalDashboard,
    isPersonal,
    loadHostMode,
    applyPersonalMode,
    loadCores,
    populateCoreSelect,
    renderCoreSelects,
    changeCoreSelection,
    selectCore,
    agenticState,
    agenticCoreId,
    refreshAgenticCore,
    renderAgenticReadout,
    setRunningCore,
    coreCardMenuItems,
    closeCoreCardMenu,
    // presets.js calls this from the card contextmenu handler.
    coreCardMenu: openCoreCardMenu,
  };

  // ---- Auto-start (skipped by the node:vm tests via readyState) -------------
  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => { void startPersonalDashboard(); });
    } else {
      void startPersonalDashboard();
    }
  }
})();

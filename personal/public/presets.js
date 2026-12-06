"use strict";

(() => {
  const selector = element("core-preset-select");
  const runtime = element("core-preset-runtime");
  const edit = element("core-preset-edit");
  const model = element("core-preset-model");
  const effort = element("core-preset-effort");
  const form = element("core-preset-form");
  const cardList = element("agent-list");
  const cardFooter = element("workbench-agent-footer");
  const selected = {};
  let presets = [];
  let assignments = {};
  let saving = false;
  let selectionRequest = 0;
  let assignmentBusy = false;
  let workbenchSurfaceChosen = false;
  let routeTouched = false;

  function node(tag, className, text = "") {
    const item = document.createElement(tag);
    item.className = className;
    if (text) item.textContent = text;
    return item;
  }

  function button(label, className, action) {
    const item = node("button", className, label);
    item.type = "button";
    item.addEventListener("click", action);
    return item;
  }

  function modalRow(label, field) {
    const row = node("div", "modal-row");
    const caption = node("label", "modal-label", label);
    caption.htmlFor = field.id;
    row.append(caption, field);
    return row;
  }

  const dialog = node("dialog", "core-settings-dialog");
  dialog.setAttribute("aria-labelledby", "core-settings-title");
  const modal = node("div", "modal agent-settings-modal");
  const heading = node("h2", "modal-title", "Core settings");
  heading.id = "core-settings-title";
  const modalBody = node("div", "modal-body agent-settings-body");
  const modalButtons = node("div", "modal-buttons");
  const errorNote = node("p", "modal-hint modal-error-hint");
  errorNote.setAttribute("role", "alert");
  const provider = node("select", "modal-select");
  provider.id = "core-settings-provider";
  provider.append(option("configured", "Configured CLI"), option("chatgpt-plan", "ChatGPT plan"),
    option("openai-compatible", "OpenAI-compatible"));
  const endpoint = node("input", "modal-input");
  endpoint.id = "core-settings-endpoint";
  endpoint.readOnly = true;
  const endpointChoice = node("select", "modal-select");
  endpointChoice.id = "core-settings-omp-endpoint";
  const endpointRow = modalRow("Base URL", endpoint);
  const endpointChoiceRow = modalRow("Base URL", endpointChoice);
  endpointChoiceRow.hidden = true;
  const search = node("input", "modal-input");
  search.type = "search";
  search.placeholder = "Search models…";
  search.setAttribute("aria-label", "Search models");
  const refresh = button("Refresh", "modal-btn modal-btn-secondary", refreshCatalog);
  const reset = element("core-memory-reset");
  const save = element("core-preset-save");
  const nameField = element("core-preset-name");
  const modelRow = element("core-preset-model-row");
  const modelText = element("core-preset-model-text");
  const modelTextRow = element("core-preset-model-text-row");
  const effortRow = element("core-preset-effort-row");
  const modelLabel = node("label", "modal-label", "Model");
  modelLabel.htmlFor = model.id;
  const modelListRow = node("div", "agent-settings-inline");
  const modelHint = node("p", "modal-hint");
  const remove = button("Delete core", "modal-btn modal-btn-secondary", deleteCore);
  const ideCorePicker = node("div", "ide-core-picker");
  const ideCoreList = node("div", "ide-core-options");
  ideCoreList.id = "agent-select";
  ideCoreList.hidden = true;
  ideCoreList.setAttribute("role", "listbox");
  ideCoreList.setAttribute("aria-label", "Saved coding cores");
  const ideCoreAvatar = node("span", "agent-avatar-placeholder", "?");
  ideCoreAvatar.setAttribute("aria-hidden", "true");
  const ideCoreButton = button("", "agent-avatar-btn", toggleIdeCorePicker);
  ideCoreButton.id = "agent-avatar-btn";
  ideCoreButton.setAttribute("aria-haspopup", "listbox");
  ideCoreButton.setAttribute("aria-expanded", "false");
  ideCoreButton.setAttribute("aria-controls", ideCoreList.id);
  ideCoreButton.append(ideCoreAvatar);
  const ideCoreSummary = node("div", "ide-core-summary");
  const ideCoreName = node("span", "ide-core-name");
  const ideCoreModel = node("span", "ide-core-model");
  ideCoreSummary.append(ideCoreName, ideCoreModel);
  ideCorePicker.append(ideCoreButton, ideCoreSummary, ideCoreList);
  ideCorePicker.hidden = true;
  element("native-runtime-control")?.prepend(ideCorePicker);
  const legacyForm = form.parentElement;
  form.className = "core-settings-form";
  nameField.classList.add("modal-input");
  for (const select of [edit, runtime, model, effort]) select.classList.add("modal-select");
  modelText.classList.add("modal-input");
  for (const row of [modelRow, modelTextRow, effortRow]) row.classList.add("modal-row");
  modelListRow.append(model, refresh);
  modelRow.replaceChildren(modelLabel, search, modelListRow, modelHint);
  effortRow.querySelector("label").classList.add("modal-label");
  reset.classList.add("modal-btn", "modal-btn-secondary");
  save.classList.add("modal-btn", "modal-btn-primary");
  modalBody.append(modalRow("Core to edit", edit), modalRow("Name", nameField),
    modalRow("Provider", provider), modalRow("Runtime", runtime), endpointRow, endpointChoiceRow,
    modelRow, modelTextRow, effortRow, errorNote, reset);
  modalButtons.append(remove, button("Cancel", "modal-btn modal-btn-secondary", () => dialog.close()), save);
  form.replaceChildren(modalBody, modalButtons);
  modal.append(heading, form);
  dialog.append(modal);
  document.body.append(dialog);
  if (legacyForm?.tagName === "DETAILS") {
    legacyForm.replaceWith(button("Manage core cards", "modal-btn modal-btn-secondary", () => openEditor()));
  }
  if (cardFooter) {
    cardFooter.append(button("+ New core", "modal-btn modal-btn-secondary", () => openEditor()));
  }
  if (cardList) {
    selector.hidden = true;
    const caption = document.querySelector('label[for="core-preset-select"]');
    if (caption) caption.hidden = true;
  }

  function option(value, label, disabled = false) {
    const row = document.createElement("option");
    row.value = value;
    row.textContent = label;
    row.disabled = disabled;
    return row;
  }

  function surface() {
    if (mode === "files-view") return mode;
    return workbenchAgent === "direct" ? "direct" : "chat-workbench";
  }

  function storageKey(surfaceName) {
    return `control-room.core.${surfaceName}`;
  }

  function available(preset) {
    if (preset.runtimeId === "chatgpt-plan") return planModels.some(({ id }) => id === preset.model);
    if (preset.provider === "openai-compatible") {
      return (window.openAICompatibleProviders?.() || []).some(({ id }) => id === preset.runtimeId);
    }
    const cli = runtimeOptions.find(({ id }) => id === preset.runtimeId);
    if (!cli || cli.available === false) return false;
    if (preset.provider !== "chatgpt-plan") return true;
    const selectedModel = planModels.find(({ id }) => id === preset.model);
    return Boolean(selectedModel && (!preset.effort || selectedModel.reasoningEfforts?.includes(preset.effort)));
  }

  function preference(surfaceName) {
    if (!(surfaceName in selected)) {
      try {
        selected[surfaceName] = sessionStorage.getItem(storageKey(surfaceName));
      } catch {
        selected[surfaceName] = null;
      }
    }
    const task = surfaceName === "files-view" ? "coding" : "conversation";
    const lookup = selected[surfaceName] === null
      ? assignments[task] || (task === "coding" ? assignments.conversation : null)
      : selected[surfaceName];
    const preset = presets.find(({ id }) => id === lookup);
    if (!preset) return null;
    return (preset.runtimeId === "chatgpt-plan") === (surfaceName === "direct") ? preset : null;
  }

  window.activeCorePreset = preference;

  function savePreference(surfaceName, id) {
    selected[surfaceName] = id;
    try {
      sessionStorage.setItem(storageKey(surfaceName), id);
    } catch {
      // The selection remains available on the current page.
    }
  }

  window.clearCorePreset = (surfaceName) => {
    savePreference(surfaceName, "");
    renderSelector();
  };

  function renderAssignments() {
    for (const task of ["conversation", "coding"]) {
      const field = element(`core-default-${task}`);
      const options = presets.filter(({ runtimeId }) => task !== "coding" || runtimeId !== "chatgpt-plan");
      field.replaceChildren(option("", task === "coding" ? "Same as conversation" : "No default"),
        ...options.map(({ id, name }) => option(id, name)));
      field.value = assignments[task] || "";
      field.disabled = assignmentBusy;
    }
    const inherited = presets.find(({ id }) => id === assignments.conversation);
    show("coding-core-note", !assignments.coding && inherited?.runtimeId === "chatgpt-plan"
      ? "The conversation core works without a workspace. Choose an IDE runtime for coding."
      : "");
  }

  function setupCoreOptions() {
    const entries = presets.filter(available).map((preset) => ({
      value: `preset:${preset.id}`, label: preset.name, preset,
    }));
    for (const cli of runtimeOptions) {
      if (!cli.available || cli.aliasFor || (cli.family === "oh-my-pi" && !cli.model)) continue;
      if (entries.some(({ preset }) => preset?.runtimeId === cli.id && preset.provider === "configured")) continue;
      entries.push({ value: `runtime:${cli.id}`, label: cli.model && !cli.name.includes(cli.model) ? `${cli.name} · ${cli.model}` : cli.name, runtimeId: cli.id, provider: "configured" });
    }
    for (const plan of planModels) {
      if (entries.some(({ preset }) => preset?.runtimeId === "chatgpt-plan" && preset.model === plan.id)) continue;
      entries.push({
        value: `plan:${plan.id}`, label: `${plan.name} · ChatGPT plan`, runtimeId: "chatgpt-plan",
        provider: "chatgpt-plan", model: plan.id,
      });
    }
    return entries;
  }

  function renderSetupCores() {
    const field = element("setup-conversation-core");
    const previous = field.value;
    const entries = setupCoreOptions();
    field.replaceChildren(option("", "Choose a core", true),
      ...entries.map(({ value, label }) => option(value, label)), option("later", "Choose later in Settings"));
    if (entries.some(({ value }) => value === previous) || previous === "later" && field.dataset.explicit === "true") {
      field.value = previous;
    } else {
      field.value = entries.length ? "" : "later";
    }
    renderSetupMemoryChoice();
  }

  function renderSetupMemoryChoice() {
    const core = element("setup-conversation-core").value;
    const writer = element("setup-memory-writer");
    writer.disabled = !core || core === "later";
    if (writer.disabled) writer.checked = false;
    element("setup-memory-note").hidden = !writer.checked;
  }

  window.coreSettingsCatalog = () => ({ presets: [...presets], assignments: { ...assignments } });
  window.configureSetupCore = async (value) => {
    if (value === "later") return null;
    const chosen = setupCoreOptions().find((item) => item.value === value);
    if (!chosen) throw new Error("The selected core is unavailable. Choose a conversation core in Settings.");
    let preset = chosen.preset;
    if (!preset) {
      let name = chosen.label.slice(0, 50);
      const existing = new Set(presets.map(({ name }) => name.toLowerCase()));
      for (let copy = 2; existing.has(name.toLowerCase()); copy++) name = `${chosen.label.slice(0, 46)} ${copy}`;
      preset = await request("/api/core-presets", {
        body: { name, runtimeId: chosen.runtimeId, provider: chosen.provider, model: chosen.model || null },
      });
      presets.push(preset);
    }
    ({ assignments } = await request("/api/core-assignments/conversation", {
      method: "PUT", body: { presetId: preset.id },
    }));
    renderCatalog();
    document.dispatchEvent(new CustomEvent("core-preset-ready"));
    return preset;
  };

  element("setup-conversation-core").addEventListener("change", ({ target }) => {
    target.dataset.explicit = "true";
    renderSetupMemoryChoice();
  });
  element("setup-memory-writer").addEventListener("change", renderSetupMemoryChoice);

  function applyStartupAssignment() {
    if (workbenchSurfaceChosen || mode !== "chat-workbench" || workbenchAgent !== "codex") return;
    if (preference("chat-workbench") || selected["chat-workbench"] !== null) return;
    const preferred = preference("direct");
    if (preferred && selected.direct === null && available(preferred)) {
      workbenchAgent = "direct";
      setMode("chat-workbench");
    }
  }

  function renderSelector() {
    const current = preference(surface());
    selector.replaceChildren(option("", "Manual selection"),
      ...presets.map((preset) => {
        const opensWorkbench = mode === "files-view" && preset.runtimeId === "chatgpt-plan";
        const suffix = !available(preset) ? " (unavailable)" : opensWorkbench ? " (opens Workbench)" : "";
        return option(preset.id, preset.name + suffix, !available(preset));
      }));
    selector.value = current?.id || "";
    if (cardList) renderCards(current);
    renderIdeCorePicker();
    show("core-preset-status", current
      ? available(current) ? "Matching sessions can resume." : "This core is unavailable. Choose another core."
      : "");
  }

  function closeIdeCorePicker(restoreFocus = false) {
    if (ideCoreList.hidden) return;
    ideCoreList.hidden = true;
    ideCoreButton.setAttribute("aria-expanded", "false");
    if (restoreFocus && !ideCorePicker.hidden) ideCoreButton.focus();
  }

  function toggleIdeCorePicker() {
    if (!ideCoreList.hidden) {
      closeIdeCorePicker(true);
      return;
    }
    renderIdeCorePicker();
    ideCoreList.hidden = false;
    ideCoreButton.setAttribute("aria-expanded", "true");
    const current = ideCoreList.querySelector('[aria-selected="true"]:not(:disabled)');
    (current || ideCoreList.querySelector("button:not(:disabled)"))?.focus();
  }

  function renderIdeCorePicker() {
    ideCorePicker.hidden = mode !== "files-view";
    if (ideCorePicker.hidden) {
      closeIdeCorePicker();
      return;
    }
    const active = preference("files-view");
    const runtime = runtimeOptions.find(({ id }) => id === active?.runtimeId);
    const choices = presets.filter(({ runtimeId }) => runtimeId !== "chatgpt-plan");
    const name = active?.name || "Manual runtime";
    const model = active?.model || runtime?.model;
    ideCoreAvatar.textContent = active ? Array.from(name)[0].toUpperCase() : "?";
    ideCoreAvatar.className = active ? "agent-avatar-initials" : "agent-avatar-placeholder";
    ideCoreName.textContent = name;
    ideCoreModel.textContent = [model, active?.effort].filter(Boolean).join(" · ");
    ideCoreButton.title = `Choose coding core (${name})`;
    ideCoreButton.setAttribute("aria-label", ideCoreButton.title);
    const option = (preset) => {
      const item = button(preset?.name || "Manual runtime", "ide-core-option", () => {
        closeIdeCorePicker(true);
        return choosePreset(preset?.id || "");
      });
      item.setAttribute("role", "option");
      item.tabIndex = -1;
      item.setAttribute("aria-selected", String((preset?.id || null) === (active?.id || null)));
      item.dataset.coreId = preset?.id || "";
      item.disabled = Boolean(preset && !available(preset));
      if (item.disabled) item.append(" (unavailable)");
      return item;
    };
    const focus = ideCoreList.contains(document.activeElement) ? document.activeElement.dataset.coreId : null;
    ideCoreList.replaceChildren(option(null), ...choices.map(option));
    if (focus !== null) {
      [...ideCoreList.querySelectorAll("button:not(:disabled)")].find((item) => item.dataset.coreId === focus)?.focus();
    }
  }

  ideCorePicker.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !ideCoreList.hidden) {
      event.preventDefault();
      event.stopPropagation();
      closeIdeCorePicker(true);
      return;
    }
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    if (ideCoreList.hidden) {
      toggleIdeCorePicker();
      return;
    }
    const items = [...ideCoreList.querySelectorAll("button:not(:disabled)")];
    const active = items.indexOf(document.activeElement);
    const index = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
      : event.key === "ArrowDown" ? (active + 1) % items.length
        : (active < 0 ? items.length - 1 : (active + items.length - 1) % items.length);
    items[index]?.focus();
  });
  document.addEventListener("pointerdown", (event) => {
    if (!ideCorePicker.contains(event.target)) closeIdeCorePicker();
  });
  document.addEventListener("focusin", (event) => {
    if (!ideCorePicker.contains(event.target)) closeIdeCorePicker();
  });

  const CORE_ORDER_KEY = "control-room.core-order";

  function readCoreOrder() {
    try {
      const raw = JSON.parse(localStorage.getItem(CORE_ORDER_KEY) || "[]");
      return Array.isArray(raw) ? raw.filter((id) => typeof id === "string") : [];
    } catch { return []; }
  }

  function writeCoreOrder(ids) {
    try { localStorage.setItem(CORE_ORDER_KEY, JSON.stringify(ids)); } catch { /* ignore */ }
  }

  function rankById(ids) {
    return new Map(ids.map((id, index) => [id, index]));
  }

  function sortByOrder(list) {
    const order = readCoreOrder();
    if (!order.length) return list;
    const rank = rankById(order);
    return list.slice().sort((a, b) =>
      (rank.has(a.id) ? rank.get(a.id) : Infinity) - (rank.has(b.id) ? rank.get(b.id) : Infinity));
  }

  function reorderFromDom() {
    const ids = [...cardList.querySelectorAll(".agent-card")].map((el) => el.dataset.agentId);
    if (!ids.length) return;
    writeCoreOrder(ids);
    const rank = rankById(ids);
    presets = presets.slice().sort((a, b) =>
      (rank.has(a.id) ? rank.get(a.id) : Infinity) - (rank.has(b.id) ? rank.get(b.id) : Infinity));
  }

  let dragState = null;

  function attachReorder(handle, row) {
    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      dragState = { row, handle, pointerId: event.pointerId };
      row.classList.add("dragging");
      try { handle.setPointerCapture(event.pointerId); } catch { /* ignore */ }
    });
    handle.addEventListener("pointermove", (event) => {
      if (!dragState || event.pointerId !== dragState.pointerId) return;
      event.preventDefault();
      const target = [...cardList.querySelectorAll(".agent-card:not(.dragging)")].find((card) => {
        const rect = card.getBoundingClientRect();
        return event.clientY < rect.top + rect.height / 2;
      });
      if (target) cardList.insertBefore(row, target);
      else cardList.appendChild(row);
    });
    const finish = (event) => {
      if (!dragState || (event && event.pointerId !== dragState.pointerId)) return;
      try { handle.releasePointerCapture(dragState.pointerId); } catch { /* ignore */ }
      dragState = null;
      row.classList.remove("dragging");
      reorderFromDom();
    };
    handle.addEventListener("pointerup", finish);
    handle.addEventListener("pointercancel", finish);
    handle.addEventListener("keydown", (event) => {
      if (!event.altKey || (event.key !== "ArrowUp" && event.key !== "ArrowDown")) return;
      event.preventDefault();
      const cards = [...cardList.querySelectorAll(".agent-card")];
      const from = cards.indexOf(row);
      const to = from + (event.key === "ArrowUp" ? -1 : 1);
      if (to < 0 || to >= cards.length) return;
      if (event.key === "ArrowUp") cardList.insertBefore(row, cards[to]);
      else cardList.insertBefore(row, cards[to].nextSibling);
      reorderFromDom();
      handle.focus();
    });
  }

  function renderCards(current) {
    const rows = sortByOrder(presets).map((preset) => {
      const active = current?.id === preset.id;
      const ready = available(preset);
      const cli = runtimeOptions.find(({ id }) => id === preset.runtimeId);
      const label = preset.runtimeId === "chatgpt-plan" ? "ChatGPT plan"
        : preset.provider === "chatgpt-plan" ? "Codex · ChatGPT plan"
          : preset.provider === "openai-compatible"
            ? (window.openAICompatibleProviders?.() || []).find(({ id }) => id === preset.runtimeId)?.name || "OpenAI-compatible"
            : cli?.name || preset.runtimeId;
      const row = node("div", `agent-card${active ? " active" : ""}${ready ? "" : " is-disabled"}`);
      row.dataset.agentId = preset.id;
      const main = button("", "agent-card-main", () => choosePreset(preset.id));
      main.disabled = !ready;
      main.setAttribute("aria-pressed", String(active));
      const avatar = node("div", "agent-card-avatar has-initial", Array.from(preset.name)[0]?.toUpperCase() || "?");
      avatar.setAttribute("aria-hidden", "true");
      const info = node("div", "agent-card-info");
      const nameRow = node("div", "agent-card-name-row");
      const name = node("div", "agent-card-name", preset.name);
      name.title = preset.name;
      nameRow.append(name);
      info.append(nameRow, node("div", "agent-card-role", label));
      const led = node("div", `agent-card-led ${ready ? "ready" : "offline"}`);
      led.title = ready ? "Available" : "Unavailable";
      main.append(avatar, info, led);
      const bar = node("div", "agent-card-status-bar");
      const grip = node("button", "core-card-grip");
      grip.type = "button";
      grip.tabIndex = 0;
      grip.setAttribute("aria-label", `Reorder ${preset.name}`);
      grip.setAttribute("title", "Drag to reorder (Alt+↑/↓)");
      grip.innerHTML = "<svg viewBox='0 0 16 16' aria-hidden='true'>" +
        "<circle cx='5' cy='4' r='1.3'/><circle cx='11' cy='4' r='1.3'/>" +
        "<circle cx='5' cy='8' r='1.3'/><circle cx='11' cy='8' r='1.3'/>" +
        "<circle cx='5' cy='12' r='1.3'/><circle cx='11' cy='12' r='1.3'/></svg>";
      bar.append(grip);
      const status = preset.model || cli?.model || "CLI default";
      if (status) bar.append(node("span", "agent-status-pill", status));
      if (preset.effort) bar.append(node("span", "agent-status-pill", preset.effort));
      const settings = button("Settings", "core-card-settings", () => openEditor(preset.id));
      settings.setAttribute("aria-label", `Settings for ${preset.name}`);
      bar.append(settings);
      row.append(main, bar);
      attachReorder(grip, row);
      return row;
    });
    if (!rows.length) rows.push(node("p", "status", "No saved cores."));
    cardList.replaceChildren(...rows);
  }

  function routeOptions() {
    const variants = ompVariants();
    const choices = runtimeOptions.filter(({ available, family }) => available !== false &&
      (family !== "oh-my-pi" || !variants.length)).map((cli) => ({
      key: cli.id, runtimeId: cli.id, provider: "configured",
      name: cli.model ? `${cli.name} · ${cli.model}` : cli.name,
    }));
    if (variants.length) choices.push({
      key: "omp-family", runtimeId: "oh-my-pi", provider: "configured", name: "Oh My Pi",
    });
    for (const item of (window.openAICompatibleProviders?.() || [])) {
      choices.push({ key: `oc:${item.id}`, runtimeId: item.id, provider: "openai-compatible", name: item.name });
    }
    choices.push({ key: "direct-plan", runtimeId: "chatgpt-plan", provider: "chatgpt-plan", name: "Direct conversation" });
    if (runtimeOptions.some(({ id, planSupported, available }) =>
      id === "codex" && planSupported && available !== false)) {
      choices.push({ key: "codex-plan", runtimeId: "codex", provider: "chatgpt-plan", name: "Codex" });
    }
    return choices;
  }

  function ompVariants() {
    return runtimeOptions.filter((cli) => cli.family === "oh-my-pi" && cli.available !== false &&
      !cli.aliasFor && typeof cli.endpoint === "string" && typeof cli.model === "string");
  }

  function renderModelChoices() {
    const selectedId = model.value;
    const savedEffort = effort.value;
    const route = routeOptions().find(({ key }) => key === runtime.value);
    const plan = route?.provider === "chatgpt-plan";
    const omp = route?.key === "omp-family";
    const compatible = route?.provider === "openai-compatible";
    endpointRow.hidden = omp;
    endpointChoiceRow.hidden = !omp;
    if (omp) {
      const previous = endpointChoice.value;
      const endpoints = [...new Set(ompVariants().map((cli) => cli.endpoint))];
      endpointChoice.replaceChildren(...endpoints.map((url) => option(url, url)));
      if (endpoints.includes(previous)) endpointChoice.value = previous;
    }
    modelRow.hidden = !route || compatible;
    modelTextRow.hidden = !compatible;
    search.hidden = !plan && !omp;
    model.required = (plan || omp) && !compatible;
    model.disabled = !plan && !omp;
    const query = search.value.trim().toLowerCase();
    const models = planModels.filter(({ id, name }) => id === selectedId ||
      !query || `${name} ${id}`.toLowerCase().includes(query));
    const cli = runtimeOptions.find(({ id }) => id === route?.runtimeId);
    const nativeModels = omp ? ompVariants().filter((item) => item.endpoint === endpointChoice.value &&
      (item.id === selectedId || !query || `${item.model} ${item.modelProvider}`.toLowerCase().includes(query))) : [];
    model.replaceChildren(option("", plan || omp ? "Choose a model" : cli?.model || "CLI default"),
      ...(plan ? models.map(({ id, name }) => option(id, name))
        : nativeModels.map((item) => option(item.id, `${item.model} · ${item.modelProvider}`))));
    if (Array.from(model.options).some((item) => item.value === selectedId)) model.value = selectedId;
    const providerItem = compatible
      ? (window.openAICompatibleProviders?.() || []).find(({ id }) => id === route.runtimeId) : null;
    endpoint.value = plan ? "https://api.openai.com/v1"
      : compatible ? providerItem?.baseUrl || "OpenAI-compatible endpoint"
        : cli?.endpoint || "Configured by the CLI";
    modelHint.textContent = compatible
      ? "Enter the model ID, for example deepseek/deepseek-v4.1-flash."
      : plan && !planModels.length
        ? "Connect a ChatGPT account with plan usage to list models."
        : !plan && !omp && route ? "This runtime selects its model in the CLI configuration." : "";
    const reasoning = route?.key === "codex-plan" && cli?.supportsReasoningEffort
      ? planModels.find(({ id }) => id === model.value)?.reasoningEfforts || [] : [];
    element("core-preset-effort-row").hidden = !reasoning.length;
    effort.replaceChildren(option("", "Default"), ...reasoning.map((level) => option(level, level)));
    if (reasoning.includes(savedEffort)) effort.value = savedEffort;
  }

  function renderRouteChoices(preferred = runtime.value) {
    const choices = routeOptions().filter((item) => item.provider === provider.value);
    runtime.replaceChildren(option("", "Choose a runtime"), ...choices.map(({ key, name }) => option(key, name)));
    if (choices.some(({ key }) => key === preferred)) runtime.value = preferred;
    else if (choices.length === 1) runtime.value = choices[0].key;
    renderModelChoices();
  }

  async function refreshCatalog() {
    refresh.disabled = true;
    errorNote.textContent = "";
    try {
      if (provider.value === "configured") {
        await loadNativeRuntimes(undefined, { refresh: true });
      } else if (!planAccountId) {
        errorNote.textContent = "Connect a ChatGPT account first.";
      } else {
        const account = planAccountId;
        const { models } = await request("/api/chatgpt-auth/models?refresh=1");
        if (account === planAccountId) {
          planModels = models;
          document.dispatchEvent(new CustomEvent("core-catalog-change"));
          renderNativeProviderControls();
        }
      }
    } catch (error) {
      errorNote.textContent = error.message;
    } finally {
      refresh.disabled = false;
    }
  }

  function editFields(id) {
    const preset = presets.find((item) => item.id === id);
    edit.value = preset?.id || "";
    heading.textContent = preset ? `Core settings: ${preset.name}` : "New core";
    reset.hidden = !preset;
    remove.hidden = !preset;
    search.value = "";
    nameField.value = preset?.name || "";
    provider.value = preset?.provider || "configured";
    const route = routeOptions().find(({ runtimeId, provider }) =>
      runtimeId === preset?.runtimeId && provider === preset?.provider);
    const alias = runtimeOptions.find(({ id }) => id === preset?.runtimeId)?.aliasFor;
    const cli = ompVariants().find(({ id }) => id === (alias || preset?.runtimeId));
    renderRouteChoices(cli ? "omp-family" : route?.key || "");
    if (cli) {
      endpointChoice.value = cli.endpoint;
      renderModelChoices();
    }
    model.value = cli?.id || (preset?.provider === "openai-compatible" ? "" : preset?.model) || "";
    modelText.value = preset?.provider === "openai-compatible" ? preset.model || "" : "";
    renderModelChoices();
    effort.value = preset?.effort || "";
    routeTouched = false;
  }

  function openEditor(id = "") {
    errorNote.textContent = "";
    editFields(id);
    if (!dialog.open) dialog.showModal();
    nameField.focus();
  }

  async function deleteCore() {
    const preset = presets.find(({ id }) => id === edit.value);
    if (!preset || !window.confirm(`Delete the core “${preset.name}”?`)) return;
    try {
      await request(`/api/core-presets/${encodeURIComponent(preset.id)}`, { method: "DELETE" });
      window.releaseCardMemoryGrant(preset.id);
      for (const target of ["chat-workbench", "files-view", "direct"]) {
        if (preference(target)?.id === preset.id) savePreference(target, "");
      }
      dialog.close();
      await loadPresets();
    } catch (error) {
      errorNote.textContent = error.message;
    }
  }

  function renderCatalog() {
    const previous = runtime.value;
    const editing = edit.value;
    edit.replaceChildren(option("", "New card"), ...presets.map(({ id, name }) => option(id, name)));
    if (presets.some(({ id }) => id === editing)) edit.value = editing;
    element("core-memory-reset").hidden = !edit.value;
    renderRouteChoices(previous);
    renderSelector();
    renderAssignments();
    renderSetupCores();
    applyStartupAssignment();
    document.dispatchEvent(new CustomEvent("core-settings-catalog-change"));
  }

  async function loadPresets() {
    try {
      const [saved, defaults] = await Promise.allSettled([
        request("/api/core-presets"), request("/api/core-assignments"),
      ]);
      if (saved.status === "rejected") throw saved.reason;
      presets = saved.value.presets;
      if (defaults.status === "fulfilled") assignments = defaults.value.assignments;
      else show("core-preset-error", defaults.reason.message);
      renderCatalog();
      document.dispatchEvent(new CustomEvent("core-preset-ready"));
    } catch (error) {
      show("core-preset-error", error.message);
    }
  }

  function applyPreset(preset) {
    workbenchSurfaceChosen = true;
    const target = preset.runtimeId === "chatgpt-plan" ? "direct"
      : mode === "files-view" ? "files-view" : "chat-workbench";
    savePreference(target, preset.id);
    window.activateMemoryDestination({ presetId: preset.id });
    if (target !== "files-view") {
      workbenchAgent = target === "direct" ? "direct" : "codex";
      setMode("chat-workbench");
    }
    document.dispatchEvent(new CustomEvent("core-preset-change", { detail: { surface: target, preset } }));
    renderSelector();
  }

  async function choosePreset(id) {
    const preset = presets.find((row) => row.id === id);
    const serial = ++selectionRequest;
    const from = mode;
    const agent = workbenchAgent;
    const stillCurrent = () => serial === selectionRequest && mode === from && workbenchAgent === agent;
    renderSelector();
    show("core-preset-error");
    if (!preset) {
      const target = surface();
      window.clearCorePreset(target);
      window.activateMemoryDestination(null);
      document.dispatchEvent(new CustomEvent("core-preset-change", { detail: { surface: target, preset: null } }));
      return;
    }
    if (!available(preset)) return;
    try {
      const choice = await window.authorizeMemoryDestination({ presetId: preset.id }, stillCurrent);
      if (!stillCurrent()) return;
      if (choice.accepted) applyPreset(preset);
      else if (choice.remembered) show("core-preset-status", "Memory lookups were canceled for this card. Reset its choice in Manage core cards to change it.");
    } catch (error) {
      if (stillCurrent()) show("core-preset-error", error.message);
    }
  }
  selector.addEventListener("change", () => choosePreset(selector.value));
  edit.addEventListener("change", () => editFields(edit.value));
  provider.addEventListener("change", () => {
    routeTouched = true;
    search.value = "";
    renderRouteChoices("");
  });
  search.addEventListener("input", renderModelChoices);
  endpointChoice.addEventListener("change", () => {
    routeTouched = true;
    search.value = "";
    model.value = "";
    renderModelChoices();
  });
  element("core-memory-reset").addEventListener("click", async (event) => {
    const card = presets.find(({ id }) => id === edit.value);
    if (!card) return;
    const button = event.currentTarget;
    button.disabled = true;
    show("core-preset-error");
    try {
      await window.forgetCardMemoryChoice(card.id);
      show("core-preset-status", `Memory choice reset for ${card.name}.`);
    } catch (error) {
      show("core-preset-error", error.message);
    } finally {
      button.disabled = false;
    }
  });
  for (const field of [runtime, model]) field.addEventListener("change", () => {
    routeTouched = true;
    renderModelChoices();
  });
  document.addEventListener("core-catalog-change", renderCatalog);
  document.addEventListener("openai-providers-change", renderCatalog);
  document.addEventListener("mode-change", renderSelector);
  document.addEventListener("workbench-agent-change", () => {
    workbenchSurfaceChosen = true;
    renderSelector();
  });

  for (const task of ["conversation", "coding"]) {
    element(`core-default-${task}`).addEventListener("change", async (event) => {
      if (assignmentBusy) return;
      assignmentBusy = true;
      const presetId = event.target.value || null;
      renderAssignments();
      show("core-preset-error");
      try {
        ({ assignments } = await request(`/api/core-assignments/${task}`, {
          method: "PUT", body: { presetId },
        }));
        renderCatalog();
        document.dispatchEvent(new CustomEvent("core-preset-ready"));
      } catch (error) {
        show("core-preset-error", error.message);
      } finally {
        assignmentBusy = false;
        renderAssignments();
      }
    });
  }

  element("core-preset-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const route = routeOptions().find(({ key }) => key === runtime.value);
    const name = element("core-preset-name").value.trim();
    const compatible = route?.provider === "openai-compatible";
    if (saving || !route || !name || ((route.provider === "chatgpt-plan" || route.key === "omp-family") && !model.value)
        || (compatible && !modelText.value.trim())) return;
    const prior = presets.find(({ id }) => id === edit.value);
    const priorAlias = runtimeOptions.find(({ id }) => id === prior?.runtimeId)?.aliasFor;
    const selectedRuntime = route.key === "omp-family"
      ? (!routeTouched && priorAlias === model.value ? prior.runtimeId : model.value)
      : route.runtimeId;
    const activeSurfaces = prior ? ["chat-workbench", "files-view", "direct"]
      .filter((destination) => preference(destination)?.id === prior.id) : [];
    saving = true;
    element("core-preset-save").disabled = true;
    show("core-preset-error");
    try {
      const preset = await request(prior ? `/api/core-presets/${encodeURIComponent(prior.id)}` : "/api/core-presets", {
        method: prior ? "PUT" : "POST",
        body: {
          name, runtimeId: selectedRuntime, provider: route.provider,
          model: route.provider === "chatgpt-plan" ? model.value || null
            : compatible ? modelText.value.trim() : null,
          effort: route.key === "codex-plan" ? effort.value || null : null,
        },
      });
      if (prior) {
        if (["runtimeId", "provider", "model", "effort"].some((key) => preset[key] !== prior[key])) {
          window.releaseCardMemoryGrant(prior.id);
          for (const destination of activeSurfaces) {
            savePreference(destination, "");
            if (destination !== "direct") window.retainManualNativeRoute?.(destination, prior);
          }
        }
        presets = presets.map((existing) => existing.id === preset.id ? preset : existing);
      }
      else presets.push(preset);
      event.target.reset();
      dialog.close();
      renderCatalog();
      document.dispatchEvent(new CustomEvent("core-preset-ready"));
      const routeChanged = prior && activeSurfaces.length
        && ["runtimeId", "provider", "model", "effort"].some((key) => preset[key] !== prior[key]);
      show("core-preset-status", routeChanged
        ? `Saved ${preset.name}. Select the card again to use its updated destination.` : `Saved ${preset.name}.`);
    } catch (error) {
      errorNote.textContent = error.message;
    } finally {
      saving = false;
      element("core-preset-save").disabled = false;
    }
  });

  renderCatalog();
  loadPresets();
})();

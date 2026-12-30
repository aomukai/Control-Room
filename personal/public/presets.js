"use strict";

(() => {
  const selector = element("core-preset-select");
  const ideCard = element("ide-card");
  const form = element("core-preset-form");
  const cardList = element("agent-list");
  const selected = {};
  let presets = [];
  let effortPolicy = {};
  let assignments = {};
  let saving = false;
  let selectionRequest = 0;
  let assignmentBusy = false;
  let workbenchSurfaceChosen = false;
  let poolLoad = null;      // {id, status} while that card's local model loads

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

  function option(value, label, disabled = false) {
    const row = document.createElement("option");
    row.value = value;
    row.textContent = label;
    row.disabled = disabled;
    return row;
  }

  function modalRow(label, field) {
    const row = node("div", "modal-row");
    const caption = node("label", "modal-label", label);
    caption.htmlFor = field.id;
    row.append(caption, field);
    return row;
  }

  function inlineRow(label, ...fields) {
    const row = node("div", "modal-row");
    const caption = node("label", "modal-label", label);
    const line = node("div", "agent-settings-inline");
    line.append(...fields);
    row.append(caption, line);
    return row;
  }

  // ---- Provider templates ----------------------------------------------------
  // Endpoint base URLs are data (see personal/provider-templates.json) so new
  // compatible providers can be contributed without touching the runtime. Local
  // templates can also be saved from Settings. Credentials stay on saved
  // connections, never in a template.
  const CUSTOM_PROVIDER_TEMPLATE = { key: "custom", label: "Custom", baseUrl: "" };
  const providerTemplates = () => window.openAICompatibleTemplates?.() || [];
  function providerPresets() {
    return [
      ...providerTemplates().map(({ id, name, baseUrl, note }) => ({
        key: `template:${id}`, label: name, baseUrl, note: note || "",
      })),
      CUSTOM_PROVIDER_TEMPLATE,
    ];
  }

  // ---- Wizard dialog ---------------------------------------------------------
  const dialog = node("dialog", "core-settings-dialog");
  dialog.setAttribute("aria-labelledby", "core-settings-title");
  const modal = node("div", "modal agent-settings-modal");
  const heading = node("h2", "modal-title", "New core card");
  heading.id = "core-settings-title";
  const sealNote = node("p", "modal-hint core-seal-note");
  sealNote.id = "core-wizard-seal-note";
  const modalBody = node("div", "modal-body agent-settings-body");
  const modalButtons = node("div", "modal-buttons");
  const errorNote = node("p", "modal-hint modal-error-hint");
  errorNote.setAttribute("role", "alert");

  const edit = element("core-preset-edit");
  edit.classList.add("modal-select");
  const nameField = element("core-preset-name");
  nameField.classList.add("modal-input");

  const presetNote = node("p", "modal-hint");
  presetNote.hidden = true;

  const baseUrlField = node("input", "modal-input");
  baseUrlField.id = "core-wizard-baseurl";
  baseUrlField.autocomplete = "off";
  baseUrlField.spellcheck = false;
  baseUrlField.placeholder = "https://api.openai.com/v1";

  const modelField = node("input", "modal-input");
  modelField.id = "core-wizard-model";
  modelField.autocomplete = "off";
  modelField.spellcheck = false;
  modelField.placeholder = "Enter a model ID or fetch the catalog";
  const modelList = node("select", "modal-select");
  modelList.hidden = true;
  modelList.setAttribute("aria-label", "Fetched models");
  const modelStatus = node("p", "modal-hint");
  modelStatus.setAttribute("role", "status");
  let catalogRequest = 0;
  modelList.addEventListener("change", () => {
    if (modelList.value) modelField.value = modelList.value;
  });
  modelList.id = "core-wizard-model-list";
  const fetchModels = button("Fetch models", "modal-btn modal-btn-secondary", doFetchModels);

  const apiKeyField = node("input", "modal-input");
  apiKeyField.id = "core-wizard-key";
  apiKeyField.type = "password";
  apiKeyField.autocomplete = "off";
  apiKeyField.spellcheck = false;
  const keyHint = node("p", "modal-hint");

  const endpointSelect = node("select", "modal-select");
  endpointSelect.id = "core-wizard-endpoint";
  const deleteEndpoint = button("Delete saved connection", "modal-btn modal-btn-secondary", doDeleteEndpoint);

  const cliSelect = node("select", "modal-select");
  cliSelect.id = "core-wizard-cli";
  const browseCli = button("Browse…", "modal-btn modal-btn-secondary", openCliBrowse);
  const cliNote = node("p", "modal-hint", "Leave blank for chat-only.");

  // Per-card internet access for the non-agent (simple) chat. Governs whether
  // this card's direct chat runs SearXNG search+fetch automatically each turn.
  const internetField = node("input", "");
  internetField.type = "checkbox";
  internetField.id = "core-wizard-internet";
  internetField.checked = true;
  const internetLabel = node("label", "modal-checkbox-row");
  internetLabel.htmlFor = internetField.id;
  internetLabel.append(internetField, node("span", "", "Internet access in non-agent chat"));
  const internetHint = node("p", "modal-hint", "Let this card’s direct chat search the web (non-agent chat only).");
  const internetRow = node("div", "modal-row");
  internetRow.append(internetLabel, internetHint);

  // Per-card model limits. Blank falls back to the model's own default; the
  // numbers are persisted on the sealed card and sent on every inference.
  const contextField = node("input", "modal-input");
  contextField.id = "core-wizard-context";
  contextField.type = "number";
  contextField.min = "1";
  contextField.step = "1";
  contextField.placeholder = "Leave blank for the model default";
  const maxTokensField = node("input", "modal-input");
  maxTokensField.id = "core-wizard-maxtokens";
  maxTokensField.type = "number";
  maxTokensField.min = "1";
  maxTokensField.step = "1";
  maxTokensField.placeholder = "Leave blank for the default";
  const contextRow = modalRow("Context window (tokens)", contextField);
  const maxTokensRow = modalRow("Max output tokens", maxTokensField);

  // Per-card Memory choice (Ask / On / Off). Writes the same per-card stored
  // consent choice the chat-inline prompt uses; the session "Remember" latch on
  // the chat panel is separate and is never changed here.
  const memoryButtons = {};
  const memorySegment = node("div", "memory-segment");
  for (const [key, text] of [["ask", "Ask"], ["on", "On"], ["off", "Off"]]) {
    const choiceButton = button(text, "memory-segment-btn", () => setCardMemory(key));
    choiceButton.dataset.choice = key;
    memoryButtons[key] = choiceButton;
    memorySegment.append(choiceButton);
  }
  const memoryHint = node("p", "modal-hint",
    "Ask: prompt on first chat. On: remember this card's chats. Off: never remember this card.");
  const memoryLabel = node("label", "modal-label", "Memory");
  const memoryRow = node("div", "modal-row");
  memoryRow.append(memoryLabel, memorySegment, memoryHint);

  const save = element("core-preset-save");
  const reset = element("core-memory-reset");
  let parentId = null;
  const remove = button("Archive core", "modal-btn modal-btn-secondary", archiveCore);
  const clone = button("Clone", "modal-btn modal-btn-secondary", () => editFields(edit.value, true));
  const sealButton = button("Seal core", "modal-btn modal-btn-secondary", sealFromEditor);
  sealButton.hidden = true;
  const unsealButton = button("Unseal core", "modal-btn modal-btn-secondary", unsealFromEditor);
  unsealButton.hidden = true;
  save.classList.add("modal-btn", "modal-btn-primary");
  reset.classList.add("modal-btn", "modal-btn-secondary");

  const endpointRow = inlineRow("Provider connection", endpointSelect, deleteEndpoint);
  const connectionHint = node("p", "modal-hint");
  connectionHint.id = "core-wizard-connection-hint";
  endpointSelect.setAttribute("aria-describedby", connectionHint.id);
  const planLogin = button("Sign in with ChatGPT", "modal-btn modal-btn-secondary", connectPlan);
  planLogin.hidden = true;
  endpointRow.append(connectionHint, presetNote, planLogin);
  const modelInline = node("div", "agent-settings-inline");
  modelInline.append(modelField, fetchModels);
  const modelLabel = node("label", "modal-label", "Model");
  modelLabel.htmlFor = modelField.id;
  const modelRowEl = node("div", "modal-row");
  modelRowEl.append(modelLabel, modelInline, modelStatus, modelList);
  const keyRow = node("div", "modal-row");
  const keyLabel = node("label", "modal-label", "API key");
  keyLabel.htmlFor = apiKeyField.id;
  keyRow.append(keyLabel, apiKeyField, keyHint);
  const baseUrlRow = modalRow("Base URL", baseUrlField);

  const coreCardRow = modalRow("Core card", edit);
  const nameRow = modalRow("Card name", nameField);
  const cliRow = inlineRow("Run in IDE via (optional)", cliSelect, browseCli);
  const effortField = node("select", "modal-select");
  effortField.id = "core-wizard-effort";
  const effortRow = modalRow("Reasoning effort", effortField);
  const effortCustomField = node("input", "modal-input");
  effortCustomField.type = "text";
  effortCustomField.id = "core-wizard-effort-custom";
  const effortCustomLabel = node("label", "modal-label", "Custom reasoning effort");
  effortCustomLabel.htmlFor = effortCustomField.id;
  effortCustomLabel.hidden = true;
  effortCustomField.hidden = true;
  const effortHint = node("p", "status");
  effortRow.append(effortCustomLabel, effortCustomField, effortHint);
  function effortChoices(plan, cli, model, url) {
    if (plan) {
      const advertised = planModels.find((row) => row.id === model)?.reasoningEfforts || [];
      const allowed = effortPolicy.plan?.[cli];
      return Array.isArray(allowed) ? allowed.filter((level) => advertised.includes(level)) : [];
    }
    const levels = !cli && effortPolicy.api?.[url]?.[model];
    if (Array.isArray(levels)) return levels;
    // The runtime publishes its own vocabulary for CLI/IDE cards and endpoints
    // discovery cannot reach, so the select is populated rather than empty.
    return Array.isArray(effortPolicy.runtime) ? effortPolicy.runtime : [];
  }

  function supportsEffort(preset) {
    if (preset.effort == null) return true;
    const endpoint = providerList().find(({ id }) => id === preset.endpoint);
    return effortChoices(preset.provider === "chatgpt-plan", preset.cli, preset.model,
      endpoint?.baseUrl?.replace(/\/+$/, "")).includes(preset.effort);
  }

  function renderEfforts(selected = effortField.value) {
    const model = modelField.value.trim();
    const cli = cliSelect.value;
    const url = baseUrlField.value.trim().replace(/\/+$/, "");
    const choices = effortChoices(isPlan(), cli, model, url);
    const unknown = selected && selected !== "__custom__" && !choices.includes(selected);
    const options = [option("", "Runtime default"), ...choices.map((level) => option(level, level))];
    if (unknown) options.push(option(selected, selected));
    options.push(option("__custom__", "Other…"));
    effortField.replaceChildren(...options);
    effortField.value = unknown || selected === "__custom__" ? "__custom__" : selected || "";
    if (unknown) effortCustomField.value = selected;
    const custom = effortField.value === "__custom__";
    effortCustomField.hidden = effortCustomLabel.hidden = !custom;
    const sealed = Boolean(presets.find(({ id }) => id === edit.value)?.sealedAt);
    // The row is always visible: an operator may pin effort on any card, and where
    // discovery is unavailable the level can be typed under Other….
    effortRow.hidden = false;
    effortField.disabled = sealed;
    effortCustomField.disabled = sealed;
    effortHint.textContent = choices.length ? ""
      : "This runtime publishes no levels; type one, or leave Runtime default.";
    effortHint.hidden = !effortHint.textContent;
  }
  for (const field of [cliSelect, modelList, effortField]) {
    field.addEventListener("change", () => renderEfforts());
  }
  for (const field of [baseUrlField, modelField]) field.addEventListener("input", () => renderEfforts());
  const WIZARD_STEPS = [
    { label: "Connect", rows: [endpointRow, baseUrlRow, keyRow] },
    { label: "Choose a model", rows: [modelRowEl] },
    { label: "Name and finish", rows: [nameRow, contextRow, maxTokensRow, cliRow, cliNote, effortRow, internetRow, memoryRow] },
  ];
  let wizardActive = false;
  let wizardStep = 0;
  const wizardBar = node("div", "core-wizard-bar");
  const wizardProgress = node("span", "core-wizard-progress");
  const wizardSkip = button("Skip wizard", "core-wizard-skip", () => setWizard(false));
  wizardBar.append(wizardProgress, wizardSkip);
  const wizardBack = button("Back", "modal-btn modal-btn-secondary", () => changeWizardStep(-1));
  const wizardNext = button("Next", "modal-btn modal-btn-primary", () => changeWizardStep(1));

  modalBody.append(
    wizardBar,
    sealNote,
    coreCardRow,
    nameRow,
    contextRow, maxTokensRow,
    endpointRow,
    baseUrlRow,
    keyRow, modelRowEl,
    cliRow, cliNote, effortRow,
    internetRow,
    memoryRow,
    errorNote, reset,
  );
  modalButtons.append(wizardBack, clone, remove, sealButton, unsealButton, button("Cancel", "modal-btn modal-btn-secondary", () => dialog.close()), wizardNext, save);
  form.replaceChildren(modalBody, modalButtons);
  modal.append(heading, form);
  dialog.append(modal);
  document.body.append(dialog);

  // ---- Voluntary seal prompt -------------------------------------------------
  // Saving a card no longer seals it automatically. After a card is created the
  // operator is asked once whether to seal it now or keep it editable; the answer
  // is remembered under SEAL_PROMPT_KEY so the prompt can be dismissed for good.
  const SEAL_PROMPT_KEY = "control-room.core-seal-prompt.v1";
  const sealPrompt = node("dialog", "core-settings-dialog core-seal-prompt");
  const sealPromptModal = node("div", "modal agent-settings-modal");
  const sealPromptTitle = node("h2", "modal-title", "Seal this core?");
  const sealPromptNote = node("p", "modal-hint",
    "Sealing freezes this card — endpoint, model, CLI, internet access, its limits and its delegations — so every run and memory records which model and settings produced it. Only its name stays editable; clone it to change anything else. Sealing freezes those settings until you unseal the card.");
  const sealPromptSkip = node("input", "");
  sealPromptSkip.type = "checkbox";
  sealPromptSkip.id = "core-seal-prompt-skip";
  const sealPromptSkipLabel = node("label", "modal-checkbox-row");
  sealPromptSkipLabel.htmlFor = sealPromptSkip.id;
  sealPromptSkipLabel.append(sealPromptSkip, node("span", "", "Do not show this again"));
  const sealPromptButtons = node("div", "modal-buttons");
  let sealPromptTarget = null;
  const rememberSealPromptSkip = () => {
    if (sealPromptSkip.checked) localStorage.setItem(SEAL_PROMPT_KEY, "hidden");
  };
  const sealPromptKeep = button("Keep editable", "modal-btn modal-btn-secondary", () => {
    rememberSealPromptSkip();
    sealPrompt.close();
  });
  const sealPromptSeal = button("Seal core", "modal-btn modal-btn-primary", async () => {
    rememberSealPromptSkip();
    const preset = sealPromptTarget;
    sealPrompt.close();
    if (preset) await sealCard(preset);
  });
  sealPromptButtons.append(sealPromptKeep, sealPromptSeal);
  sealPromptModal.append(sealPromptTitle, sealPromptNote, sealPromptSkipLabel, sealPromptButtons);
  sealPrompt.append(sealPromptModal);
  document.body.append(sealPrompt);

  function askToSeal(preset) {
    if (localStorage.getItem(SEAL_PROMPT_KEY) === "hidden") return;
    sealPromptTarget = preset;
    sealPromptSkip.checked = false;
    sealPrompt.showModal();
  }

  // Replace the legacy details form with a launch button, and add the card-list entry.
  const legacyForm = element("core-preset-settings");
  if (legacyForm?.tagName === "DETAILS") {
    const manage = button("Manage core cards", "modal-btn modal-btn-secondary", () => openEditor());
    manage.id = "btn-manage-core-cards";
    legacyForm.replaceWith(manage);
  }
  if (cardList) {
    selector.hidden = true;
    const caption = document.querySelector('label[for="core-preset-select"]');
    if (caption) caption.hidden = true;
  }

  // ---- CLI browse dialog (declared in index.html) ----------------------------
  const cliBrowseDialog = element("cli-browse-dialog");
  const cliBrowsePath = element("cli-browse-path");
  const cliBrowseList = element("cli-folder-list");
  const cliBrowseUp = element("cli-browse-up");
  const cliBrowseHome = element("cli-browse-home");
  const cliBrowseAdd = element("cli-browse-add");
  const cliBrowseCancel = element("cli-browse-cancel");
  const cliBrowseFile = element("cli-browse-file");
  const cliBrowseName = element("cli-browse-name");
  const cliBrowseArgs = element("cli-browse-args");
  let browsePath = null;
  if (cliBrowseDialog) {
    cliBrowseUp.addEventListener("click", () => loadBrowse(cliBrowseUp.dataset.parent || null));
    cliBrowseHome.addEventListener("click", () => loadBrowse(null));
    cliBrowseCancel.addEventListener("click", () => cliBrowseDialog.close());
    cliBrowseAdd.addEventListener("click", addCliFromBrowse);
  }

  // ---- helpers ---------------------------------------------------------------
  function surface() {
    if (mode === "files-view") return mode;
    return workbenchAgent === "direct" ? "direct" : "chat-workbench";
  }

  function storageKey(surfaceName) {
    return `control-room.core.${surfaceName}`;
  }

  function providerList() {
    return window.openAICompatibleProviders?.() || [];
  }

  function available(preset) {
    if (!supportsEffort(preset)) return false;
    if (preset.provider === "chatgpt-plan") return planModels.some(({ id }) => id === preset.model);
    if (preset.endpoint) {
      return providerList().some(({ id }) => id === preset.endpoint);
    }
    if (preset.cli) {
      const cli = runtimeOptions.find(({ id }) => id === preset.cli);
      return !cli || cli.available !== false;
    }
    return false; // A name-only card is not yet usable.
  }

  // Why a saved core cannot be used on this host, in the operator's terms. Only
  // called once `available` is already false, so the final branch is the honest
  // generic. A subscription card is held to the provider's own state: the reason
  // names the unconnected plan rather than loosening the restriction.
  function unavailableReason(preset) {
    if (!supportsEffort(preset)) return "Reasoning effort unavailable. Refresh the catalog or clone with Runtime default.";
    if (preset.provider === "chatgpt-plan") {
      const usable = planStatus?.state === "connected" && planStatus.planUsage;
      return usable ? "ChatGPT plan has no model on this host" : "ChatGPT plan not connected on this host";
    }
    if (preset.endpoint) {
      return providerList().some(({ id }) => id === preset.endpoint)
        ? "Provider connection unavailable" : "Provider connection is not on this host";
    }
    if (preset.cli) {
      const cli = runtimeOptions.find(({ id }) => id === preset.cli);
      if (cli && cli.available === false) return "Runtime unavailable on this host";
    }
    return "Unavailable";
  }

  function preference(surfaceName) {
    // On the personal dashboard the IDE runs Mercury's Agentic core only: the
    // choice is stored by Mercury, independently of browser preferences.
    if (surfaceName === "files-view" && window.personalDashboard?.isPersonal?.()) {
      const id = window.personalDashboard.agenticCoreId?.();
      const preset = id ? presets.find((row) => row.id === id) : null;
      return preset && preset.cli ? preset : null;
    }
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
    return surfaceName === "direct" || (surfaceName === "files-view" && !preset.cli) ? null : preset;
  }

  window.activeCorePreset = preference;
  window.corePresetById = (id) => presets.find((preset) => preset.id === id) || null;

  function savePreference(surfaceName, id) {
    selected[surfaceName] = id;
    // The personal dashboard has no selector to remember; its IDE core is the
    // host's, not a per-browser choice.
    if (surfaceName === "files-view" && window.personalDashboard?.isPersonal?.()) return;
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
      const options = presets.filter((preset) => task !== "coding" || preset.cli);
      field.replaceChildren(option("", task === "coding" ? "Same as conversation" : "No default"),
        ...options.map(({ id, name }) => option(id, name)));
      field.value = assignments[task] || "";
      field.disabled = assignmentBusy;
    }
    const inherited = presets.find(({ id }) => id === assignments.conversation);
    show("coding-core-note", !assignments.coding && inherited && !inherited.cli
      ? "The conversation core works without a workspace. Choose an IDE runtime for coding."
      : "");
  }

  function setupCoreOptions() {
    const entries = presets.filter(available).map((preset) => ({
      value: `preset:${preset.id}`, label: preset.name, preset,
    }));
    for (const cli of runtimeOptions) {
      if (!cli.available || cli.aliasFor || (cli.family === "oh-my-pi" && !cli.model)) continue;
      if (entries.some(({ preset }) => preset?.cli === cli.id && !preset?.endpoint)) continue;
      entries.push({ value: `runtime:${cli.id}`, label: cli.model && !cli.name.includes(cli.model) ? `${cli.name} · ${cli.model}` : cli.name, cli: cli.id });
    }
    for (const plan of planModels) {
      if (entries.some(({ preset }) => preset?.provider === "chatgpt-plan" && preset.model === plan.id)) continue;
      entries.push({
        value: `plan:${plan.id}`, label: `${plan.name} · ChatGPT plan`, cli: "codex", model: plan.id,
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
        body: { name, endpoint: chosen.endpoint || null, model: chosen.model || null, cli: chosen.cli || null },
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
    // Cards without a CLI are chat-only: they never appear in the IDE/workspace picker.
    const choices = surface() === "files-view" ? presets.filter((preset) => preset.cli) : presets;
    selector.replaceChildren(option("", "Manual selection"),
      ...choices.map((preset) => {
        const reason = available(preset) ? "" : unavailableReason(preset);
        return option(preset.id, reason ? `${preset.name} (${reason})` : preset.name, Boolean(reason));
      }));
    selector.value = current?.id || "";
    renderIdeCore();
    if (cardList) renderCards(current);
    show("core-preset-status", current
      ? available(current) ? "Matching sessions can resume." : "This core is unavailable. Choose another core."
      : "");
  }

  function renderIdeCore() {
    // The personal IDE has a Mercury selector above the chat. Keep the
    // current session binding visible beside active tasks.
    const personal = Boolean(window.personalDashboard?.isPersonal?.());
    const filesView = surface() === "files-view";
    const readout = element("ide-core-readout");
    ideCard.hidden = personal || !filesView;
    if (readout) {
      readout.hidden = !(personal && filesView);
      if (!readout.hidden) window.personalDashboard?.renderAgenticReadout?.(readout);
    }
    if (personal || ideCard.hidden) return;
    const current = preference(surface());
    if (filesView) {
      const cards = document.createElement("optgroup");
      cards.label = "Saved cores";
      cards.append(...presets.map((preset) => {
        const reason = !preset.cli ? "Chat only" : !available(preset) ? unavailableReason(preset) : "";
        const entry = option(preset.id, reason ? `${preset.name} (${reason})` : preset.name, Boolean(reason));
        entry.title = preset.name;
        return entry;
      }));
      // The toolbar shows saved cores only; a manual route is chosen under
      // Settings → CLI runtimes and reads as "No core" here.
      const placeholder = option("", "Choose a core", true);
      ideCard.replaceChildren(...(current ? [cards] : [placeholder, cards]));
      ideCard.value = current?.id || "";
      ideCard.title = current?.name || "Choose a core";
    }
  }

  // ---- Free-canvas positioning + docking ---------------------------------------
  // Cards float anywhere on the workbench canvas. Positions are kept in
  // localStorage (per browser), reusing the app's control-room.core.* convention.
  // Cards whose edges are flush form a docked group; the group is derived from
  // positions and mirrored into a companion key so it survives reloads.
  const CORE_POSITIONS_KEY = "control-room.core-positions";
  const CORE_GROUPS_KEY = "control-room.core-groups";
  const DRAG_THRESHOLD = 5;   // px before a press counts as a drag, not a click
  const DOCK_THRESHOLD = 14;  // px gap at which two cards snap flush and dock
  const STACK_GAP = 20;       // px between freshly stacked cards (kept > DOCK_THRESHOLD)

  function readCorePositions() {
    try {
      const raw = JSON.parse(localStorage.getItem(CORE_POSITIONS_KEY) || "{}");
      return raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
    } catch { return {}; }
  }

  function writeCorePositions(map) {
    try { localStorage.setItem(CORE_POSITIONS_KEY, JSON.stringify(map)); } catch { /* ignore */ }
  }

  function readCoreGroups() {
    try {
      const raw = JSON.parse(localStorage.getItem(CORE_GROUPS_KEY) || "[]");
      return Array.isArray(raw)
        ? raw.filter((group) => Array.isArray(group) && group.length > 1)
        : [];
    } catch { return []; }
  }

  function writeCoreGroups(groups) {
    try { localStorage.setItem(CORE_GROUPS_KEY, JSON.stringify(groups)); } catch { /* ignore */ }
  }

  function cardBox(row) {
    return {
      id: row.dataset.agentId,
      left: row.offsetLeft, top: row.offsetTop,
      right: row.offsetLeft + row.offsetWidth,
      bottom: row.offsetTop + row.offsetHeight,
    };
  }

  // Proximity is only a drop suggestion. Only aligned, touching cards travel together.
  function docked(a, b) {
    return (a.left === b.left && (a.bottom === b.top || b.bottom === a.top))
      || (a.top === b.top && (a.right === b.left || b.right === a.left));
  }

  function recomputeGroups() {
    const boxes = Array.from(cardList.querySelectorAll(".agent-card"))
      .filter((row) => row.dataset.agentId).map(cardBox);
    const parent = {};
    for (const box of boxes) parent[box.id] = box.id;
    const find = (id) => { while (parent[id] !== id) { parent[id] = parent[parent[id]]; id = parent[id]; } return id; };
    const union = (a, b) => { const ra = find(a); const rb = find(b); if (ra !== rb) parent[ra] = rb; };
    for (let i = 0; i < boxes.length; i++) {
      for (let j = i + 1; j < boxes.length; j++) {
        if (docked(boxes[i], boxes[j])) union(boxes[i].id, boxes[j].id);
      }
    }
    const byRoot = {};
    for (const box of boxes) { const root = find(box.id); (byRoot[root] = byRoot[root] || []).push(box.id); }
    const groups = Object.values(byRoot).filter((group) => group.length > 1);
    writeCoreGroups(groups);
    const inGroup = new Set(groups.flat());
    for (const row of cardList.querySelectorAll(".agent-card")) {
      row.classList.toggle("is-docked", inGroup.has(row.dataset.agentId));
    }
    return groups;
  }

  function translate(origins, dx, dy) {
    for (const { row, left, top } of origins) {
      row.style.left = `${left + dx}px`;
      row.style.top = `${top + dy}px`;
    }
  }

  function settle(origins, separate) {
    const moved = new Set(origins.map(({ row }) => row));
    const boxes = origins.map(({ row }) => cardBox(row));
    const fixed = Array.from(cardList.querySelectorAll(".agent-card"))
      .filter(row => !moved.has(row)).map(cardBox);
    const fits = (x, y) => boxes.every(a =>
      a.left + x >= 0 && a.top + y >= 0 &&
      a.right + x <= cardList.clientWidth && a.bottom + y <= cardList.clientHeight &&
      fixed.every(b => a.right + x <= b.left || a.left + x >= b.right ||
        a.bottom + y <= b.top || a.top + y >= b.bottom));
    let best = null;
    function consider(x, y) {
      const distance = Math.hypot(x, y);
      if (Math.max(Math.abs(x), Math.abs(y)) <= DOCK_THRESHOLD &&
          (!best || distance < best.distance) && fits(x, y)) best = { x, y, distance };
    }
    if (!separate) {
      for (const a of boxes) for (const b of fixed) {
        consider(b.right - a.left, b.top - a.top);
        consider(b.left - a.right, b.top - a.top);
        consider(b.left - a.left, b.bottom - a.top);
        consider(b.left - a.left, b.top - a.bottom);
      }
    }
    if (best) {
      translate(origins.map(({ row }) => ({ row, ...cardBox(row) })), best.x, best.y);
    } else if (!fits(0, 0)) {
      translate(origins, 0, 0);
    }
  }

  // Place each card at its saved spot, or stack new cards down the left edge.
  function layoutCards(rows) {
    const positions = readCorePositions();
    const occupied = rows.map(row => positions[row.dataset.agentId])
      .filter(pos => Number.isFinite(pos?.x) && Number.isFinite(pos?.y));
    let cursorY = 12;
    let cursorX = 12;
    for (const row of rows) {
      if (!(row instanceof HTMLElement) || !row.dataset.agentId) continue;
      const saved = positions[row.dataset.agentId];
      if (saved && Number.isFinite(saved.x) && Number.isFinite(saved.y)) {
        row.style.left = `${saved.x}px`;
        row.style.top = `${saved.y}px`;
      } else {
        const width = row.offsetWidth || 240;
        const height = row.offsetHeight || 104;
        while (true) {
          if (cursorY + height > cardList.clientHeight &&
              cursorX + 2 * width + STACK_GAP <= cardList.clientWidth) {
            cursorX += width + STACK_GAP;
            cursorY = 12;
          }
          if (!occupied.some(pos => Math.abs(pos.x - cursorX) < width + STACK_GAP &&
              Math.abs(pos.y - cursorY) < height + STACK_GAP)) break;
          cursorY += height + STACK_GAP;
        }
        row.style.left = `${cursorX}px`;
        row.style.top = `${cursorY}px`;
        cursorY += height + STACK_GAP;
      }
      attachCardDrag(row, saved?.locked);
    }
    recomputeGroups();
  }

  let suppressCardClick = false;

  // Save the whole layout on interaction so untouched cards keep their slots on refresh.
  function currentPositions() {
    const positions = readCorePositions();
    for (const row of cardList.querySelectorAll(".agent-card")) {
      positions[row.dataset.agentId] = {
        x: row.offsetLeft, y: row.offsetTop, locked: row.classList.contains("position-locked"),
      };
    }
    return positions;
  }

  function attachCardDrag(row, locked) {
    const id = row.dataset.agentId;
    const lock = button("", "card-position-lock", () => {
      showLock(!row.classList.contains("position-locked"));
      writeCorePositions(currentPositions());
    });
    function showLock(locked) {
      row.classList.toggle("position-locked", locked);
      lock.setAttribute("aria-pressed", String(locked));
      lock.title = locked ? "Unlock card position" : "Lock card position";
      lock.setAttribute("aria-label", lock.title);
    }
    showLock(Boolean(locked));
    row.append(lock);
    row.addEventListener("pointerenter", () => {
      const bounds = row.getBoundingClientRect();
      row.classList.toggle("tip-left", bounds.right + 330 > window.innerWidth && bounds.left >= 330);
    });
    let state = null;
    row.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || !event.isPrimary || lock.contains(event.target)) return;
      const group = !event.shiftKey && readCoreGroups().find(ids => ids.includes(id));
      const rows = group ? Array.from(cardList.querySelectorAll(".agent-card"))
        .filter(member => group.includes(member.dataset.agentId)) : [row];
      const boxes = rows.map(cardBox);
      state = {
        separate: event.shiftKey,
        locked: rows.some(member => member.classList.contains("position-locked")),
        minX: -Math.min(...boxes.map(b => b.left)),
        minY: -Math.min(...boxes.map(b => b.top)),
        maxX: cardList.clientWidth - Math.max(...boxes.map(b => b.right)),
        maxY: cardList.clientHeight - Math.max(...boxes.map(b => b.bottom)),
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        origins: rows.map((member) => ({ row: member, left: member.offsetLeft, top: member.offsetTop })),
        moved: false,
      };
      // Capture on the original hit target so quick moves stay tracked and clicks still bubble.
      event.target.setPointerCapture(event.pointerId);
    });
    row.addEventListener("pointermove", (event) => {
      if (!state || event.pointerId !== state.pointerId) return;
      const dx = event.clientX - state.startX;
      const dy = event.clientY - state.startY;
      if (!state.moved) {
        if (Math.hypot(dx, dy) < DRAG_THRESHOLD) return;
        state.moved = true;
        if (!state.locked) for (const { row } of state.origins) row.classList.add("dragging");
      }
      event.preventDefault();
      if (!state.locked) translate(state.origins,
        Math.max(state.minX, Math.min(state.maxX, Math.round(dx))),
        Math.max(state.minY, Math.min(state.maxY, Math.round(dy))));
    });
    const finish = (event) => {
      if (!state || (event && event.pointerId !== state.pointerId)) return;
      if (state.moved) {
        for (const { row } of state.origins) row.classList.remove("dragging");
        suppressCardClick = true;
        setTimeout(() => { suppressCardClick = false; }, 0);
        if (state.locked || event.type !== "pointerup") {
          translate(state.origins, 0, 0);
          state = null;
          return;
        }
        settle(state.origins, state.separate);
        writeCorePositions(currentPositions());
        recomputeGroups();
      }
      state = null;
    };
    row.addEventListener("pointerup", finish);
    row.addEventListener("pointercancel", finish);
    row.addEventListener("lostpointercapture", finish);
    // Right-click opens this card's editor (exactly what the old Settings button
    // did) and never starts a drag (pointerdown ignores non-primary buttons) or
    // opens chat (contextmenu does not fire a click). Suppress the native menu.
    row.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      // Personal dashboard: a two-item scope menu instead of the card editor.
      if (window.personalDashboard?.coreCardMenu?.(event, row.dataset.agentId)) return;
      openEditor(row.dataset.agentId);
    });
    // Capture-phase guard: swallow the click that follows a drag.
    row.addEventListener("click", (event) => {
      if (!suppressCardClick) return;
      event.preventDefault();
      event.stopPropagation();
    }, true);
  }

  // The harness (CLI) shown on the card face: the resolved runtime name for the
  // card's cli id. Oh My Pi covers both the base runtime and its per-model rows
  // (omp-model-…); a custom runtime keeps its saved name; no cli → chat only.
  function cliDisplayName(preset) {
    if (!preset.cli) return "chat only";
    const cli = runtimeOptions.find(({ id }) => id === preset.cli);
    if (!cli) return preset.cli;
    if (cli.family === "oh-my-pi") return "Oh My Pi";
    return cli.name || preset.cli;
  }

  // Hover tooltip: the model id (e.g. "deepseek/deepseek-v4.1-flash") plus the
  // endpoint name/URL when the card routes through one. Falls back to the name.
  function cardTooltip(preset) {
    const parts = [];
    const cli = runtimeOptions.find(({ id }) => id === preset.cli);
    const model = preset.model || cli?.model;
    if (model) parts.push(model);
    if (preset.endpoint) {
      const endpoint = providerList().find(({ id }) => id === preset.endpoint);
      parts.push(endpoint ? `${endpoint.name} (${endpoint.baseUrl})` : "OpenAI-compatible endpoint");
    }
    return parts.length ? parts.join(" · ") : preset.name;
  }

  const CARD_HINT = "left click: chat  ·  right click: settings";

  function renderCards(current) {
    if (window.personalDashboard?.isPersonal()) return;
    // In the IDE/workspace surface, chat-only cards (no CLI) are hidden entirely.
    const list = surface() === "files-view" ? presets.filter((preset) => preset.cli) : presets;
    element("btn-new-core")?.classList.toggle("is-attention", !list.length && mode === "chat-workbench");
    const rows = list.map((preset) => {
      const active = current?.id === preset.id;
      const ready = available(preset);
      const loading = poolLoad?.id === preset.id;
      const row = node("div", `agent-card${active ? " active" : ""}${ready ? "" : " is-disabled"}${loading ? " is-loading" : ""}`);
      row.dataset.agentId = preset.id;
      const main = button("", "agent-card-main", () => choosePreset(preset.id));
      main.disabled = !ready;
      main.setAttribute("aria-pressed", String(active));
      const avatar = node("div", "agent-card-avatar has-initial", Array.from(preset.name)[0]?.toUpperCase() || "?");
      avatar.setAttribute("aria-hidden", "true");
      const info = node("div", "agent-card-info");
      // Row 1: the card name (ellipsized, fixed).
      const name = node("div", "agent-card-name", preset.name);
      // Row 2: the CLI (harness) display name on the left, the status LED on the right.
      const cliRow = node("div", "agent-card-cli-row");
      const cliName = node("div", "agent-card-cli", loading
        ? "Loading model…"
        : `${preset.effort ? "Effort " + preset.effort : "Runtime default"} · ${cliDisplayName(preset)}`);
      const led = node("div", `agent-card-led ${loading ? "checking" : ready ? "ready" : "offline"}`);
      led.setAttribute("role", "img");
      led.setAttribute("aria-label", loading ? "Loading model" : ready ? "Available" : "Unavailable");
      cliRow.append(cliName, led);
      info.append(name, cliRow);
      main.append(avatar, info);
      // Row 3: the interaction hint strip; left-clicking it also opens chat.
      const hint = node("div", "agent-card-hint", CARD_HINT);
      hint.addEventListener("click", () => choosePreset(preset.id));
      // Exactly one hover tooltip: the model id + endpoint, as the thin CSS tooltip
      // only. No native title attribute (that was the duplicate).
      const tip = node("div", "agent-card-tooltip", cardTooltip(preset) + " · Effort: "
        + (preset.effort || "Runtime default") + (ready ? "" : " · " + unavailableReason(preset)));
      tip.append(node("div", "card-drag-help", "Drag to move the stack. Shift-drag to separate one card. A lock anchors the stack."));
      tip.setAttribute("aria-hidden", "true");
      row.append(main, hint, tip);
      return row;
    });
    if (!rows.length) rows.push(node("p", "status", "No saved cores."));
    cardList.replaceChildren(...rows);
    layoutCards(rows);
  }

  // ---- CLI choices -----------------------------------------------------------
  // The IDE harness. Existing endpoint cards run through the Oh My Pi (OMP)
  // harness, and the configured Qwen card IS OMP, so "Oh My Pi" is the default.
  function ompHarnessId() {
    const alias = runtimeOptions.find((row) => row.id === "oh-my-pi");
    if (alias) return alias.id;
    const row = runtimeOptions.find((item) => item.family === "oh-my-pi" && !item.aliasFor && item.available !== false)
      || runtimeOptions.find((item) => item.family === "oh-my-pi");
    return row?.id || "oh-my-pi";
  }

  function cliChoices() {
    const rows = runtimeOptions.filter((row) => !row.aliasFor && row.available !== false).map((row) => ({
      id: row.id,
      label: (row.family === "oh-my-pi" && !/^oh my pi/i.test(row.name) ? "Oh My Pi · " : "")
        + (row.model && !row.name.includes(row.model) ? `${row.name} · ${row.model}` : row.name),
    }));
    const harness = ompHarnessId();
    if (!rows.some((row) => row.id === harness)) rows.unshift({ id: harness, label: "Oh My Pi" });
    return rows;
  }

  function renderCliChoices(preferred = cliSelect.value) {
    if (isPlan()) {
      cliSelect.replaceChildren(option("codex", "Codex"), option("oh-my-pi", "Oh My Pi"));
      cliSelect.value = preferred === "oh-my-pi" ? preferred : "codex";
      return;
    }
    const rows = cliChoices();
    // Keep the card's own runtime selectable even if the CLI is not currently discovered.
    if (preferred && !rows.some((row) => row.id === preferred)) {
      rows.push({ id: preferred, label: `${preferred} (not detected)` });
    }
    cliSelect.replaceChildren(option("", "None — chat only"), ...rows.map((row) => option(row.id, row.label)));
    if (rows.some((row) => row.id === preferred)) cliSelect.value = preferred;
  }

  // ---- Endpoint choices ------------------------------------------------------
  let endpointEditId = null;
  let draftProvider = "";
  let planStatus = null;
  let planPolling = false;
  const isPlan = () => draftProvider === "chatgpt-plan";

  async function refreshPlanStatus() {
    const status = await request("/api/chatgpt-auth/status");
    planStatus = status;
    if (isPlan()) updateKeyHint();
    document.dispatchEvent(new CustomEvent("chatgpt-auth-change", { detail: status }));
    return status;
  }

  async function connectPlan() {
    if (planPolling) return;
    const popup = window.open("about:blank", "_blank");
    if (!popup) { modelStatus.textContent = "Allow pop-ups to open ChatGPT sign-in."; return; }
    popup.opener = null;
    planPolling = true;
    planLogin.disabled = true;
    try {
      const { authorizeUrl } = await request("/api/chatgpt-auth/start", { body: {} });
      const url = new URL(authorizeUrl);
      if (url.origin !== "https://auth.openai.com") throw new Error("Unexpected ChatGPT sign-in address.");
      popup.location.replace(url.href);
      if (isPlan()) modelStatus.textContent = "Finish sign-in and allow ChatGPT plan usage in the new window.";
      const deadline = Date.now() + 305000;
      while (Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 1800));
        const status = await request("/api/chatgpt-auth/status");
        if (status.state === "connecting") continue;
        await refreshPlanStatus();
        if (dialog.open && isPlan()) {
          if (status.planUsage) await doFetchModels();
          else modelStatus.textContent = status.error || "ChatGPT plan usage wasn’t authorized. Sign in again and allow plan usage.";
        }
        return;
      }
      if (dialog.open && isPlan()) modelStatus.textContent = "ChatGPT sign-in timed out. Try again.";
    } catch (error) {
      popup.close();
      if (dialog.open && isPlan()) modelStatus.textContent = error.message;
    } finally {
      planPolling = false;
      planLogin.disabled = false;
    }
  }

  function renderEndpointChoices() {
    const rows = providerList().slice().sort((a, b) => Number(b.hasKey) - Number(a.hasKey) || a.name.localeCompare(b.name));
    const saved = node("optgroup", "");
    saved.label = "Saved connections";
    saved.append(...rows.map(({ id, name, hasKey, baseUrl }) =>
      option(id, `${name} — ${hasKey ? "key saved" : "no key"} · ${baseUrl}`)));
    const fresh = node("optgroup", "");
    fresh.label = "Create a separate connection";
    fresh.append(...providerPresets().map(({ key, label }) => option(`new:${key}`, `New ${label} connection`)));
    endpointSelect.replaceChildren(option("", "None — no API connection"),
      option("new:chatgpt-plan", "ChatGPT subscription — Sign in with ChatGPT"), ...(rows.length ? [saved] : []), fresh);
    if (endpointEditId && !rows.some(({ id }) => id === endpointEditId)) {
      endpointSelect.append(option(endpointEditId, "Saved connection unavailable"));
    }
    endpointSelect.value = endpointEditId || (draftProvider ? `new:${draftProvider}` : "");
  }

  function updateKeyHint() {
    const endpoint = providerList().find(({ id }) => id === endpointEditId);
    const template = providerPresets().find(({ key }) => key === draftProvider);
    const reusable = endpoint && !endpoint.hasKey ? providerList().filter((item) =>
      item.hasKey && item.baseUrl === endpoint.baseUrl) : [];
    connectionHint.textContent = reusable.length === 1
      ? `This connection has no key. Choose ${reusable[0].name} — key saved to reuse it.`
      : reusable.length ? "This connection has no key. Choose a saved connection marked ‘key saved’ to reuse its key."
      : endpoint ? "Cards that use this saved connection share its URL and key."
      : endpointEditId ? "The saved connection is unavailable. Choose a connection before saving."
      : "Choose a saved connection to reuse its URL and key, or create a separate one.";
    presetNote.textContent = template?.note || "";
    presetNote.hidden = !template?.note;
    baseUrlField.readOnly = Boolean(endpointEditId);
    baseUrlRow.hidden = keyRow.hidden = !endpointEditId && !draftProvider;
    fetchModels.hidden = baseUrlRow.hidden;
    deleteEndpoint.hidden = !endpoint;
    planLogin.hidden = !isPlan();
    planLogin.textContent = planStatus?.planUsage ? "Reconnect ChatGPT" : "Sign in with ChatGPT";
    cliSelect.disabled = cardSealed();
    browseCli.disabled = cardSealed() || isPlan();
    if (isPlan()) {
      baseUrlRow.hidden = keyRow.hidden = true;
      fetchModels.hidden = false;
      connectionHint.textContent = planStatus?.state === "connected" && planStatus.planUsage
        ? "Connected to ChatGPT. Fetch your subscription models below. No API key needed."
        : "Sign in to use an eligible ChatGPT plan. This is separate from an OpenAI API key.";
      presetNote.textContent = "Workbench uses the subscription directly. The IDE uses your chosen environment.";
      presetNote.hidden = false;
    }
    keyHint.textContent = endpoint?.hasKey
      ? "Leave blank to use the saved key. Replacing it affects every card using this connection."
      : "No key is saved here. Any key you enter is saved with the connection, not the card.";
    apiKeyField.placeholder = endpoint?.hasKey ? "Using saved key" : "Enter the API key";
  }

  function loadEndpoint(id) {
    const endpoint = providerList().find((item) => item.id === id);
    if (!endpoint) return;
    endpointEditId = endpoint.id;
    draftProvider = "";
    renderCliChoices(ompHarnessId());
    endpointSelect.value = endpoint.id;
    baseUrlField.value = endpoint.baseUrl;
    resetCatalog();
    apiKeyField.value = "";
    updateKeyHint();
  }

  function beginNewEndpoint(key = "") {
    resetCatalog();
    endpointEditId = null;
    draftProvider = key;
    renderCliChoices(isPlan() ? "codex" : ompHarnessId());
    endpointSelect.value = key ? `new:${key}` : "";
    baseUrlField.value = providerPresets().find((template) => template.key === key)?.baseUrl || "";
    apiKeyField.value = "";
    updateKeyHint();
  }

  async function doDeleteEndpoint() {
    const id = endpointEditId || endpointSelect.value;
    const endpoint = providerList().find((item) => item.id === id);
    if (!endpoint) {
      errorNote.textContent = "Choose a saved endpoint to delete, or use New endpoint.";
      return;
    }
    const inUse = presets.filter((preset) => preset.endpoint === id);
    if (inUse.length && !window.confirm(`“${endpoint.name}” is used by ${inUse.length} core card(s). Delete the endpoint anyway?`)) return;
    if (!inUse.length && !window.confirm(`Delete the endpoint “${endpoint.name}”?`)) return;
    try {
      await request(`/api/openai-providers/${encodeURIComponent(id)}`, { method: "DELETE" });
      document.dispatchEvent(new CustomEvent("openai-providers-reload"));
      endpointEditId = null;
      beginNewEndpoint();
      show("core-preset-status", `Removed the endpoint ${endpoint.name}.`);
    } catch (error) {
      errorNote.textContent = error.message;
    }
  }

  function resetCatalog() {
    ++catalogRequest;
    modelList.hidden = true;
    modelList.replaceChildren();
    modelStatus.textContent = "";
    fetchModels.disabled = cardSealed();
  }

  async function doFetchModels() {
    const baseUrl = baseUrlField.value.trim().replace(/\/+$/, "");
    const saved = providerList().find(({ id }) => id === endpointEditId);
    resetCatalog();
    const serial = catalogRequest;
    if (!isPlan() && !baseUrl) { modelStatus.textContent = "Enter a base URL first."; return; }
    fetchModels.disabled = true;
    modelStatus.textContent = "Fetching models…";
    try {
      let rows;
      if (isPlan()) {
        if (!planStatus?.planUsage) throw new Error("Sign in with ChatGPT and allow plan usage first.");
        rows = (await request("/api/chatgpt-auth/models?refresh=1")).models;
      } else if (saved?.baseUrl === baseUrl && !apiKeyField.value.trim()) {
        rows = (await request(`/api/openai-providers/${encodeURIComponent(saved.id)}/models`)).models;
      } else {
        const key = apiKeyField.value.trim();
        const body = { baseUrl };
        if (key) body.apiKey = key;
        rows = (await request("/api/openai-providers/discover", { body })).models;
      }
      if (serial !== catalogRequest || !dialog.open) return;
      if (isPlan() && Array.isArray(rows)) {
        planModels = rows;
        document.dispatchEvent(new CustomEvent("core-catalog-change"));
      }
      renderEfforts();
      const ids = [...new Set((Array.isArray(rows) ? rows : []).map((row) => typeof row === "string" ? row : row?.id)
        .filter((id) => typeof id === "string" && /^[A-Za-z0-9._:/-]{1,128}$/.test(id)))].sort();
      if (!ids.length) throw new Error("The endpoint returned no selectable models.");
      const labels = new Map(rows.filter((row) => row && typeof row === "object").map(({ id, name }) => [id, name]));
      modelList.replaceChildren(option("", "Choose a fetched model…"), ...ids.map((id) => option(id,
        labels.get(id) && labels.get(id) !== id ? `${labels.get(id)} · ${id}` : id)));
      modelList.value = ids.includes(modelField.value.trim()) ? modelField.value.trim() : "";
      modelList.hidden = false;
      modelStatus.textContent = `Found ${ids.length} models. Choose below or enter an ID.`;
    } catch (error) {
      if (serial === catalogRequest) modelStatus.textContent = `Could not fetch models: ${error.message}`;
    } finally {
      if (serial === catalogRequest) fetchModels.disabled = false;
    }
  }

  // ---- CLI browse ------------------------------------------------------------
  async function openCliBrowse() {
    if (!cliBrowseDialog) return;
    show("cli-browse-error");
    cliBrowseFile.value = "";
    cliBrowseName.value = "";
    cliBrowseArgs.value = "";
    await loadBrowse(null);
    cliBrowseDialog.showModal();
    cliBrowseFile.focus();
  }

  async function loadBrowse(path) {
    try {
      const query = path ? `?path=${encodeURIComponent(path)}` : "";
      const data = await request(`/api/folders${query}`);
      browsePath = data.path;
      cliBrowsePath.textContent = data.path;
      cliBrowseUp.disabled = !data.parent;
      cliBrowseUp.dataset.parent = data.parent || "";
      const rows = (data.entries || []).map((entry) => {
        const li = document.createElement("li");
        li.append(button(entry.name, "link-button", () => loadBrowse(entry.path)));
        return li;
      });
      if (!rows.length) {
        const empty = document.createElement("li");
        empty.textContent = "No subfolders.";
        rows.push(empty);
      }
      cliBrowseList.replaceChildren(...rows);
    } catch (error) {
      show("cli-browse-error", error.message);
    }
  }

  async function addCliFromBrowse() {
    const file = cliBrowseFile.value.trim();
    if (!file) {
      show("cli-browse-error", "Enter the program name or its absolute path.");
      return;
    }
    const command = file.startsWith("/") ? file : `${browsePath || ""}/${file}`;
    const name = cliBrowseName.value.trim() || file;
    const args = cliBrowseArgs.value.trim() ? cliBrowseArgs.value.trim().split(/\s+/).filter(Boolean) : [];
    cliBrowseAdd.disabled = true;
    show("cli-browse-error");
    try {
      await request("/api/ide-runtimes", { body: { name, command, args } });
      await loadNativeRuntimes();
      cliBrowseDialog.close();
      const added = cliChoices().find((row) => row.label.startsWith(name) || row.label.includes(name));
      renderCliChoices(added?.id || "");
      show("core-preset-status", `Added the CLI ${name}.`);
    } catch (error) {
      show("cli-browse-error", error.message);
    } finally {
      cliBrowseAdd.disabled = false;
    }
  }

  // ---- Editor ----------------------------------------------------------------
  // ---- Per-card Memory segmented control (Ask / On / Off) -------------------
  function consentUrl(cardId) {
    if (typeof activeView === "undefined" || !activeView || !cardId) return null;
    return `${activeView.base}/simple-chat/${encodeURIComponent(cardId)}/memory-consent`;
  }

  function paintMemory(choice) {
    const current = choice || "ask";
    for (const [key, choiceButton] of Object.entries(memoryButtons)) {
      choiceButton.setAttribute("aria-pressed", key === current ? "true" : "false");
    }
  }

  async function loadCardMemory(cardId) {
    paintMemory("ask");
    const url = consentUrl(cardId);
    if (!url) return;
    try {
      const state = await request(url);
      paintMemory(state.choice || "ask");
    } catch (error) {
      // Consent is best-effort here; leave the control at its default.
    }
  }

  async function setCardMemory(key) {
    const card = presets.find(({ id }) => id === edit.value);
    const url = card && consentUrl(card.id);
    if (!url) return;
    const body = key === "ask" ? { decision: null }
      : { decision: key === "on" ? "allow" : "deny", remember: true };
    try {
      const state = await request(url, { body });
      paintMemory(state.choice || "ask");
      show("core-preset-status", `Memory preference saved for ${card.name}.`);
    } catch (error) {
      show("core-preset-error", error.message);
    }
  }

  function limitValue(field) {
    const raw = field.value.trim();
    if (raw === "") return null;
    return /^\d+$/.test(raw) ? Number(raw) : raw;
  }

  function cardSealed() {
    const card = presets.find(({ id }) => id === edit.value);
    return Boolean(card && card.sealedAt);
  }

  function syncSaveEnabled() {
    // A new or cloned card saves freely; an editable card whenever it has a name;
    // a sealed card only when its name changed (nothing else is editable).
    if (!edit.value) {
      save.disabled = false;
      return;
    }
    const original = presets.find(({ id }) => id === edit.value);
    const name = nameField.value.trim();
    if (!original || !name) {
      save.disabled = true;
      return;
    }
    save.disabled = Boolean(original.sealedAt) && name === original.name;
  }

  const wizardRows = [coreCardRow, ...WIZARD_STEPS.flatMap((step) => step.rows)];

  function paintWizard() {
    renderEfforts();
    const step = WIZARD_STEPS[wizardStep];
    for (const row of wizardRows) {
      const hiddenByStep = wizardActive && (row === coreCardRow || !step.rows.includes(row));
      row.classList.toggle("core-wizard-step-hidden", hiddenByStep);
    }
    wizardBar.hidden = !wizardActive;
    wizardBack.hidden = !wizardActive || wizardStep === 0;
    wizardNext.hidden = !wizardActive || wizardStep === WIZARD_STEPS.length - 1;
    if (wizardActive) {
      wizardProgress.textContent = `Step ${wizardStep + 1} of ${WIZARD_STEPS.length} · ${step.label}`;
      save.hidden = wizardStep !== WIZARD_STEPS.length - 1;
    } else {
      wizardProgress.textContent = "";
      save.hidden = false;
    }
  }

  function setWizard(active) {
    wizardActive = Boolean(active);
    paintWizard();
    errorNote.textContent = "";
    modal.scrollTop = 0;
    (wizardActive ? endpointSelect : nameField).focus();
  }

  function changeWizardStep(delta) {
    errorNote.textContent = "";
    if (delta > 0 && wizardStep === 0) {
      const value = endpointSelect.value;
      if (value.startsWith("new:") && !isPlan() && !baseUrlField.value.trim()) {
        errorNote.textContent = "Enter a base URL, or choose None — no API connection.";
        baseUrlField.focus();
        return;
      }
    }
    if (delta > 0 && wizardStep === 1 && isPlan() && !modelField.value.trim()) {
      errorNote.textContent = "Fetch and choose a ChatGPT subscription model first.";
      modelField.focus();
      return;
    }
    const next = Math.min(WIZARD_STEPS.length - 1, Math.max(0, wizardStep + delta));
    if (next === wizardStep) return;
    wizardStep = next;
    paintWizard();
    modal.scrollTop = 0;
    const focus = wizardStep === 0 ? endpointSelect : wizardStep === 1 ? modelField : nameField;
    focus.focus();
  }

  function editFields(id, cloning = false, wizard = false) {
    const preset = presets.find((item) => item.id === id);
    const card = !cloning && preset ? preset : null;
    const sealed = Boolean(card && card.sealedAt);
    wizardActive = Boolean(wizard && !card);
    wizardStep = 0;
    parentId = cloning ? preset.id : null;
    edit.value = card ? card.id : "";
    heading.textContent = sealed ? `Sealed core: ${card.name}`
      : card ? `Editable core: ${card.name}`
      : cloning ? `WIP · clone of ${preset.name}` : "New core · WIP";
    sealNote.textContent = sealed
      ? "Sealed so every run and memory records which model and settings produced it. Only its name stays editable — unseal it to change settings or delegations, or clone it for an independent editable copy. Archive retires it while keeping its history."
      : card
        ? "This card is editable: saving keeps it changeable. Seal it to freeze the card so every run and memory records which model and settings produced it."
        : cloning
          ? "Cloning creates a new editable card. The original stays unchanged, so its history remains attributable."
          : "Saving keeps this card editable. Seal it now or later to freeze it for attribution.";
    reset.hidden = remove.hidden = clone.hidden = !card;
    sealButton.hidden = !card || sealed;
    unsealButton.hidden = !card || !sealed;
    errorNote.textContent = "";
    nameField.value = cloning ? `${preset.name} copy` : preset?.name || "";
    apiKeyField.value = "";
    modelField.value = preset?.model || "";
    contextField.value = preset?.contextWindow ?? "";
    maxTokensField.value = preset?.maxTokens ?? "";
    renderEfforts(preset?.effort || "");
    internetField.checked = preset ? preset.internet !== false : true;
    endpointEditId = preset?.endpoint || null;
    const planCard = preset?.provider === "chatgpt-plan";
    draftProvider = planCard ? "chatgpt-plan" : "";
    renderEndpointChoices();
    resetCatalog();
    for (const field of [baseUrlField, modelField, fetchModels, apiKeyField,
      endpointSelect, deleteEndpoint, cliSelect, browseCli, internetField,
      contextField, maxTokensField, effortCustomField]) field.disabled = sealed;
    // A sealed card keeps only its name editable; clone it to change anything else.
    // An editable card leaves every field open.
    nameField.disabled = false;
    save.hidden = false;
    save.textContent = sealed ? "Rename" : "Save";
    syncSaveEnabled();
    // The Memory control needs a saved card and an active mind.
    for (const choiceButton of Object.values(memoryButtons)) {
      choiceButton.disabled = !card || !consentUrl(preset.id);
    }
    if (card) loadCardMemory(preset.id); else paintMemory("ask");
    if (planCard) {
      baseUrlField.value = "";
      renderCliChoices(preset.cli);
      updateKeyHint();
      paintWizard();
      return;
    }
    if (preset?.endpoint) {
      const endpoint = providerList().find((item) => item.id === preset.endpoint);
      if (endpoint) loadEndpoint(endpoint.id);
      else {
        baseUrlField.value = "";
        updateKeyHint();
      }
      renderCliChoices(preset.cli);
    } else {
      // New card, or a CLI-only / chat-only card: nothing is prefilled, so a
      // name-only save stays valid and chat-only.
      baseUrlField.value = "";
      updateKeyHint();
      renderCliChoices(preset ? preset.cli : ompHarnessId());
    }
    paintWizard();
  }

  function openEditor(id = "", wizard = false) {
    errorNote.textContent = "";
    editFields(id, false, wizard);
    if (!dialog.open) dialog.showModal();
    (wizardActive ? endpointSelect : nameField.disabled ? endpointSelect : nameField).focus();
  }

  async function archiveCore() {
    const preset = presets.find(({ id }) => id === edit.value);
    if (!preset || !window.confirm(`Archive “${preset.name}”? History stays available, but new runs are blocked.`)) return;
    try {
      await request(`/api/core-presets/${encodeURIComponent(preset.id)}`, { method: "DELETE" });
      request("/api/memory-access/forget", { body: { presetId: preset.id } }).catch(() => {});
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
    const editing = edit.value;
    edit.replaceChildren(option("", "New card"), ...presets.map(({ id, name }) => option(id, name)));
    if (presets.some(({ id }) => id === editing)) edit.value = editing;
    element("core-memory-reset").hidden = !edit.value;
    renderEndpointChoices();
    renderCliChoices();
    renderEfforts();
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
      effortPolicy = saved.value.effortPolicy || {};
      if (defaults.status === "fulfilled") assignments = defaults.value.assignments;
      else show("core-preset-error", defaults.reason.message);
      renderCatalog();
      document.dispatchEvent(new CustomEvent("core-preset-ready"));
    } catch (error) {
      show("core-preset-error", error.message);
    }
  }

  // A card whose endpoint is a local model pool (see model_pool.py) may hold a
  // cold model. Selecting it asks the host to start the load and paints that on
  // the card; one poller per selection re-renders only when the pool's state
  // changes, so a load never fights the card list's own layout.
  function paintPoolLoad(id, status) {
    poolLoad = id && status ? { id, status } : null;
    if (cardList) renderCards(preference(surface()));
  }

  async function poolWatch(preset) {
    if (!preset?.endpoint) return;
    const deadline = Date.now() + 20 * 60 * 1000;
    const waiting = (status) => Boolean(status) && status.state !== "ready" && !status.error;
    let applied;                                   // the last state painted
    // Only the fields the card paints; loading_seconds ticks every poll and must
    // not repaint an unchanged load.
    const digest = (status) => JSON.stringify(waiting(status)
      ? { state: status.state, resident: status.resident, loading: status.loading, error: status.error }
      : null);
    const paint = (status) => {
      if (digest(status) !== applied) {
        applied = digest(status);
        paintPoolLoad(waiting(status) ? preset.id : null, waiting(status) ? status : null);
      }
      return waiting(status);
    };
    try {
      let body = await request(`/api/core-presets/${preset.id}/pool`, { body: {} });
      while (body?.supported && paint(body.status) && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 1500));
        body = await request(`/api/core-presets/${preset.id}/pool`);
      }
    } catch {
      // Best effort: a card still runs without a pool, and without this route.
    } finally {
      if (applied !== undefined) paintPoolLoad(null, null);
    }
  }

  function applyPreset(preset) {
    workbenchSurfaceChosen = true;
    const target = mode === "files-view" ? "files-view" : "chat-workbench";
    savePreference(target, preset.id);
    if (target !== "files-view") {
      workbenchAgent = "codex";
      setMode("chat-workbench");
    }
    document.dispatchEvent(new CustomEvent("core-preset-change", { detail: { surface: target, preset } }));
    // A left-click on a card opens the floating workbench chat bound to it.
    if (target === "chat-workbench") window.openCardChat?.(preset);
    renderSelector();
    // Preload the card's local model, if its endpoint is a model pool.
    poolWatch(preset);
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
      document.dispatchEvent(new CustomEvent("core-preset-change", { detail: { surface: target, preset: null } }));
      return;
    }
    if (!available(preset)) return;
    window.showMemoryNotice({ presetId: preset.id });
    if (!stillCurrent()) return;
    applyPreset(preset);
  }
  window.refreshIdeCore = renderIdeCore;
  // The IDE readout follows changes to the host selection.
  document.addEventListener("agentic-core-change", renderIdeCore);
  ideCard.addEventListener("change", () => {
    if (window.personalDashboard?.isPersonal?.()) return;
    if (ideCard.value) choosePreset(ideCard.value);
  });
  selector.addEventListener("change", () => choosePreset(selector.value));
  edit.addEventListener("change", () => editFields(edit.value));
  nameField.addEventListener("input", syncSaveEnabled);
  contextField.addEventListener("input", syncSaveEnabled);
  maxTokensField.addEventListener("input", syncSaveEnabled);

  baseUrlField.addEventListener("input", resetCatalog);
  apiKeyField.addEventListener("input", resetCatalog);
  dialog.addEventListener("close", resetCatalog);
  endpointSelect.addEventListener("change", () => {
    errorNote.textContent = "";
    if (endpointSelect.value.startsWith("new:")) beginNewEndpoint(endpointSelect.value.slice(4));
    else if (endpointSelect.value) loadEndpoint(endpointSelect.value);
    else beginNewEndpoint();
    renderEfforts();
  });

  element("core-memory-reset").addEventListener("click", async (event) => {
    const card = presets.find(({ id }) => id === edit.value);
    if (!card) return;
    const button = event.currentTarget;
    button.disabled = true;
    show("core-preset-error");
    try {
      await request("/api/memory-access/forget", { body: { presetId: card.id } });
      show("core-preset-status", `Memory choice reset for ${card.name}.`);
    } catch (error) {
      show("core-preset-error", error.message);
    } finally {
      button.disabled = false;
    }
  });

  document.addEventListener("core-catalog-change", renderCatalog);
  document.addEventListener("openai-providers-change", renderCatalog);
  document.addEventListener("provider-templates-change", renderEndpointChoices);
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

  // Write the connection through to the OpenAI-compatible store when a base URL is
  // present, returning the endpoint id to bind on the card. A card may be saved
  // with no endpoint, no model and no CLI; a ChatGPT-plan card keeps its sentinel.
  async function resolveEndpoint(name) {
    const endpointId = endpointEditId;
    if (isPlan()) return endpointId || null;
    if (endpointId && !providerList().some(({ id }) => id === endpointId)) {
      throw new Error("Choose an available provider connection before saving.");
    }
    const baseUrl = baseUrlField.value.trim();
    if (!baseUrl) return endpointId || null;
    const existing = endpointEditId ? providerList().find((item) => item.id === endpointEditId) : null;
    const body = { name: existing?.name || name, baseUrl };
    if (existing && existing.baseUrl !== baseUrl.replace(/\/+$/, "")) {
      throw new Error("Choose New endpoint to change the base URL; its saved key will not be reused.");
    }
    const modelId = modelField.value.trim();
    if (modelId && !existing?.models?.includes(modelId)) {
      body.models = [...(existing?.models || []), modelId];
    }
    if (apiKeyField.value.trim()) body.apiKey = apiKeyField.value.trim();
    const endpoint = endpointEditId
      ? await request(`/api/openai-providers/${encodeURIComponent(endpointEditId)}`, { method: "PUT", body })
      : await request("/api/openai-providers", { body });
    document.dispatchEvent(new CustomEvent("openai-providers-reload"));
    return endpoint.id;
  }

  // The full definition of the card being edited: every field the store accepts,
  // with the connection already resolved to an endpoint id.
  function cardBody(name, endpointId, sourceId) {
    const cli = cliSelect.value || null;
    return {
      name, ...(sourceId ? { parentId: sourceId } : {}),
      endpoint: isPlan() && cli === "oh-my-pi" ? "chatgpt-plan" : endpointId || null,
      model: modelField.value.trim() || null, cli,
      internet: internetField.checked,
      contextWindow: limitValue(contextField), maxTokens: limitValue(maxTokensField),
      effort: (effortField.value === "__custom__" ? effortCustomField.value.trim() : effortField.value) || null,
    };
  }

  async function saveCard(name) {
    const original = presets.find(({ id }) => id === edit.value);
    if (!original || !name) return;
    saving = true;
    save.disabled = true;
    try {
      // An editable card saves its whole definition, connection included. A sealed
      // card is frozen but for its name, so a rename sends only the name.
      let body;
      if (original.sealedAt) {
        if (name === original.name) return;
        body = { name };
      } else {
        body = cardBody(name, await resolveEndpoint(name));
      }
      const preset = await request(`/api/core-presets/${encodeURIComponent(original.id)}`, {
        method: "PUT", body,
      });
      const at = presets.findIndex(({ id }) => id === original.id);
      if (at >= 0) presets[at] = preset;
      else presets.push(preset);
      dialog.close();
      renderCatalog();
      document.dispatchEvent(new CustomEvent("core-preset-ready"));
      show("core-preset-status", name !== original.name
        ? `Renamed to ${preset.name}.` : `Saved ${preset.name}.`);
    } catch (error) {
      errorNote.textContent = error.message;
    } finally {
      saving = false;
      syncSaveEnabled();
    }
  }

  // Seal a card through the seal route, replacing it in the catalog. Sealing
  // freezes the card until it is unsealed.
  async function sealCard(preset) {
    try {
      const sealed = await request(`/api/core-presets/${encodeURIComponent(preset.id)}/seal`, { method: "PUT" });
      const at = presets.findIndex(({ id }) => id === preset.id);
      if (at >= 0) presets[at] = sealed;
      renderCatalog();
      document.dispatchEvent(new CustomEvent("core-preset-ready"));
      show("core-preset-status", `Sealed ${sealed.name}.`);
      return sealed;
    } catch (error) {
      show("core-preset-error", error.message);
      return null;
    }
  }

  // Seal the card open in the editor, then repaint the editor as sealed. Sealing
  // freezes the card until it is unsealed, so the operator confirms it first.
  async function sealFromEditor() {
    const preset = presets.find(({ id }) => id === edit.value);
    if (!preset || preset.sealedAt) return;
    if (!window.confirm(`Seal “${preset.name}”? Its settings freeze until you unseal it; clone it instead for an independent editable copy.`)) return;
    const sealed = await sealCard(preset);
    if (sealed) editFields(sealed.id);
  }

  // Unseal the card open in the editor, then repaint the editor as editable.
  async function unsealFromEditor() {
    const preset = presets.find(({ id }) => id === edit.value);
    if (!preset || !preset.sealedAt) return;
    if (!window.confirm(`Unseal “${preset.name}”? It becomes editable again; re-seal it to freeze it once more.`)) return;
    try {
      const updated = await request(`/api/core-presets/${encodeURIComponent(preset.id)}/unseal`, { method: "PUT" });
      const at = presets.findIndex(({ id }) => id === preset.id);
      if (at >= 0) presets[at] = updated;
      renderCatalog();
      document.dispatchEvent(new CustomEvent("core-preset-ready"));
      show("core-preset-status", `Unsealed ${updated.name}.`);
      editFields(updated.id);
    } catch (error) {
      show("core-preset-error", error.message);
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (saving || save.hidden) return;
    const name = nameField.value.trim();
    errorNote.textContent = "";
    if (edit.value) {
      await saveCard(name);
      return;
    }
    if (effortField.value === "__custom__" && !effortCustomField.value.trim()) {
      errorNote.textContent = "Type a reasoning effort, or choose Runtime default.";
      return;
    }
    if (isPlan() && !modelField.value.trim()) {
      modelStatus.textContent = "Fetch and choose a ChatGPT subscription model first.";
      return;
    }
    if (!name) {
      errorNote.textContent = "Enter a card name.";
      return;
    }
    saving = true;
    const sourceId = parentId;
    save.disabled = true;
    try {
      const preset = await request("/api/core-presets", {
        method: "POST", body: cardBody(name, await resolveEndpoint(name), sourceId),
      });
      presets.push(preset);
      form.reset();
      dialog.close();
      renderCatalog();
      document.dispatchEvent(new CustomEvent("core-preset-ready"));
      show("core-preset-status", `Saved ${preset.name}.`);
      askToSeal(preset);
    } catch (error) {
      errorNote.textContent = error.message;
    } finally {
      saving = false;
      save.disabled = false;
    }
  });

  element("btn-new-core")?.addEventListener("click", () => openEditor("", true));

  renderCatalog();
  loadPresets();
  refreshPlanStatus().catch(() => {});
})();

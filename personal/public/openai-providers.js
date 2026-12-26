"use strict";

(() => {
  const nameField = element("openai-provider-name");
  const urlField = element("openai-provider-url");
  const insecureField = element("openai-provider-insecure");
  const keyField = element("openai-provider-key");
  const modelsField = element("openai-provider-models");
  const form = element("openai-provider-form");
  const addButton = element("openai-provider-add");
  const list = element("openai-provider-list");
  const saveButton = element("openai-provider-save");
  const cancelButton = element("openai-provider-cancel");
  const visionField = element("openai-provider-vision");
  const visionList = element("openai-provider-vision-list");
  const detectButton = element("openai-provider-detect");
  let providers = [];
  let editing = null;
  let busy = false;
  let detected = {};   // model -> bool, last value the endpoint reported
  let overrides = {};  // model -> "auto" | "always" | "never", the pending operator choice
  let chatModels = []; // models active cards name for this endpoint, not declared runtimes

  window.openAICompatibleProviders = () => providers.map((item) => ({ ...item }));

  function parseModels() {
    return (modelsField.value || "").split(/[\s,]+/).map((item) => item.trim()).filter(Boolean);
  }

  function visionModels() {
    const seen = new Set();
    const models = [];
    for (const model of [...parseModels(), ...chatModels]) {
      if (model && !seen.has(model)) { seen.add(model); models.push(model); }
    }
    return models;
  }

  function option(value, label) {
    const node = document.createElement("option");
    node.value = value;
    node.textContent = label;
    return node;
  }

  function detectedLabel(model) {
    const seen = detected[model];
    return seen === true ? "detected: images" : seen === false ? "detected: text only" : "detected: unknown";
  }

  function renderVision() {
    const declared = new Set(parseModels());
    const models = visionModels();
    visionField.hidden = models.length === 0;
    visionList.replaceChildren(...models.map((model) => {
      const li = document.createElement("li");
      const label = document.createElement("span");
      const note = declared.has(model) ? "" : " · card model (not a runtime)";
      label.textContent = `${model} · ${detectedLabel(model)}${note}`;
      const select = document.createElement("select");
      select.setAttribute("aria-label", `Image support for ${model}`);
      select.append(option("auto", "Auto"), option("always", "Always images"), option("never", "Never images"));
      select.value = overrides[model] || "auto";
      select.addEventListener("change", () => { overrides[model] = select.value; });
      li.append(label, " ", select);
      return li;
    }));
  }

  async function detectVision() {
    if (busy || !editing) return;
    busy = true;
    detectButton.disabled = true;
    show("openai-provider-error");
    try {
      const { models } = await request(`/api/openai-providers/${encodeURIComponent(editing)}/models`);
      for (const row of models) {
        if (row && typeof row === "object" && typeof row.vision === "boolean") detected[row.id] = row.vision;
      }
      renderVision();
      // The server recorded the detected values; mirror them on the listed provider
      // without resetting the form the operator is still editing.
      const item = providers.find((provider) => provider.id === editing);
      if (item) item.detected_vision = { ...(item.detected_vision || {}), ...detected };
      render();
      show("openai-provider-status", "Checked the endpoint for image support.");
    } catch (error) {
      show("openai-provider-error", error.message);
    } finally {
      busy = false;
      detectButton.disabled = false;
    }
  }

  function reset() {
    editing = null;
    detected = {};
    overrides = {};
    chatModels = [];
    form.reset();
    form.hidden = true;
    saveButton.textContent = "Add provider";
    cancelButton.hidden = true;
    detectButton.hidden = true;
    renderVision();
  }

  function startEdit(item) {
    editing = item.id;
    nameField.value = item.name;
    urlField.value = item.baseUrl;
    insecureField.checked = Boolean(item.allowInsecure);
    keyField.value = "";
    keyField.placeholder = item.hasKey ? "Leave blank to keep the saved key" : "Enter the API key";
    modelsField.value = (item.models || []).join("\n");
    detected = { ...(item.detected_vision || {}) };
    overrides = {};
    chatModels = [...(item.chatModels || [])];
    for (const [model, flag] of Object.entries(item.vision || {})) overrides[model] = flag ? "always" : "never";
    saveButton.textContent = "Save provider";
    cancelButton.hidden = false;
    detectButton.hidden = false;
    form.hidden = false;
    renderVision();
    nameField.focus();
  }

  function row(item) {
    const li = document.createElement("li");
    const info = document.createElement("span");
    const models = item.models || [];
    info.textContent = `${item.name} · ${item.baseUrl}${item.hasKey ? " · key set" : " · no key"}`
      + (item.allowInsecure ? " · plaintext http" : "")
      + (models.length ? ` · ${models.length} runtime${models.length === 1 ? "" : "s"}` : "");
    const actions = document.createElement("span");
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "link-button";
    edit.textContent = "Edit";
    edit.addEventListener("click", () => startEdit(item));
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "link-button";
    remove.textContent = "Remove";
    remove.addEventListener("click", () => removeProvider(item));
    actions.append(" ", edit, " ", remove);
    li.append(info, actions);
    return li;
  }

  function render() {
    if (!providers.length) {
      const empty = document.createElement("li");
      empty.textContent = "No OpenAI-compatible providers yet.";
      list.replaceChildren(empty);
      return;
    }
    list.replaceChildren(...providers.map(row));
  }

  function apply(status, { preserve = false } = {}) {
    providers = status.providers || [];
    if (!preserve) reset();
    render();
    document.dispatchEvent(new CustomEvent("openai-providers-change"));
  }

  async function load() {
    try {
      apply(await request("/api/openai-providers"));
    } catch (error) {
      show("openai-provider-error", error.message);
    }
  }

  async function removeProvider(item) {
    if (busy || !window.confirm(`Remove the provider “${item.name}”?`)) return;
    busy = true;
    show("openai-provider-error");
    try {
      await request(`/api/openai-providers/${encodeURIComponent(item.id)}`, { method: "DELETE" });
      await load();
      show("openai-provider-status", `Removed ${item.name}.`);
    } catch (error) {
      show("openai-provider-error", error.message);
    } finally {
      busy = false;
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    const name = nameField.value.trim();
    const baseUrl = urlField.value.trim();
    if (!name || !baseUrl) return;
    const models = parseModels();
    const vision = {};
    for (const model of visionModels()) {
      if (overrides[model] === "always" || overrides[model] === "never") vision[model] = overrides[model] === "always";
    }
    const body = { name, baseUrl, models, vision, allowInsecure: insecureField.checked };
    if (keyField.value.trim()) body.apiKey = keyField.value.trim();
    busy = true;
    saveButton.disabled = true;
    show("openai-provider-error");
    try {
      if (editing) await request(`/api/openai-providers/${encodeURIComponent(editing)}`, { method: "PUT", body });
      else await request("/api/openai-providers", { body });
      await load();
      show("openai-provider-status", `Saved ${name}. Choose it in a core card's runtime list.`);
    } catch (error) {
      show("openai-provider-error", error.message);
    } finally {
      busy = false;
      saveButton.disabled = false;
    }
  });

  addButton.addEventListener("click", () => {
    show("openai-provider-error");
    reset();
    form.hidden = false;
    // The Add disclosure is dismissible, exactly like Edit's.
    cancelButton.hidden = false;
    nameField.focus();
  });

  cancelButton.addEventListener("click", () => {
    show("openai-provider-error");
    reset();
  });

  modelsField.addEventListener("input", renderVision);
  detectButton.addEventListener("click", detectVision);

  document.addEventListener("mode-change", () => {
    if (mode === "settings-view") load();
  });
  document.addEventListener("openai-providers-reload", load);
  window.addEventListener("focus", () => { if (mode === "settings-view") load(); });
  load();
})();

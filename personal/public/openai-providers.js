"use strict";

(() => {
  const nameField = element("openai-provider-name");
  const urlField = element("openai-provider-url");
  const keyField = element("openai-provider-key");
  const modelsField = element("openai-provider-models");
  const form = element("openai-provider-form");
  const list = element("openai-provider-list");
  const saveButton = element("openai-provider-save");
  const cancelButton = element("openai-provider-cancel");
  let providers = [];
  let editing = null;
  let busy = false;

  window.openAICompatibleProviders = () => providers.map((item) => ({ ...item }));

  function parseModels() {
    return (modelsField.value || "").split(/[\s,]+/).map((item) => item.trim()).filter(Boolean);
  }

  function reset() {
    editing = null;
    form.reset();
    saveButton.textContent = "Add provider";
    cancelButton.hidden = true;
  }

  function startEdit(item) {
    editing = item.id;
    nameField.value = item.name;
    urlField.value = item.baseUrl;
    keyField.value = "";
    keyField.placeholder = item.hasKey ? "Leave blank to keep the saved key" : "Enter the API key";
    modelsField.value = (item.models || []).join("\n");
    saveButton.textContent = "Save provider";
    cancelButton.hidden = false;
    nameField.focus();
  }

  function row(item) {
    const li = document.createElement("li");
    const info = document.createElement("span");
    const models = item.models || [];
    info.textContent = `${item.name} · ${item.baseUrl}${item.hasKey ? " · key set" : " · no key"}`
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
    const body = { name, baseUrl, models: parseModels() };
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

  cancelButton.addEventListener("click", () => {
    show("openai-provider-error");
    reset();
  });

  document.addEventListener("mode-change", () => {
    if (mode === "settings-view") load();
  });
  document.addEventListener("openai-providers-reload", load);
  window.addEventListener("focus", () => { if (mode === "settings-view") load(); });
  load();
})();

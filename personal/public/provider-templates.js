"use strict";

(() => {
  const nameField = element("provider-template-name");
  const urlField = element("provider-template-url");
  const form = element("provider-template-form");
  const list = element("provider-template-list");
  const saveButton = element("provider-template-save");
  let templates = [];
  let busy = false;

  window.openAICompatibleTemplates = () => templates.map((item) => ({ ...item }));

  function row(item) {
    const li = document.createElement("li");
    const info = document.createElement("span");
    info.textContent = `${item.name} · ${item.baseUrl}${item.builtin ? " · built in" : ""}`
      + (item.note ? ` · ${item.note}` : "");
    if (!item.builtin) {
      const actions = document.createElement("span");
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "link-button";
      remove.textContent = "Remove";
      remove.addEventListener("click", () => removeTemplate(item));
      actions.append(" ", remove);
      li.append(info, actions);
    } else {
      li.append(info);
    }
    return li;
  }

  function render() {
    if (!templates.length) {
      const empty = document.createElement("li");
      empty.textContent = "No provider templates yet.";
      list.replaceChildren(empty);
      return;
    }
    list.replaceChildren(...templates.map(row));
  }

  function apply(status) {
    templates = status.templates || [];
    render();
    document.dispatchEvent(new CustomEvent("provider-templates-change"));
  }

  async function load() {
    try {
      apply(await request("/api/provider-templates"));
    } catch (error) {
      show("provider-template-error", error.message);
    }
  }

  async function removeTemplate(item) {
    if (busy || !window.confirm(`Remove the provider template “${item.name}”?`)) return;
    busy = true;
    show("provider-template-error");
    try {
      apply(await request(`/api/provider-templates/${encodeURIComponent(item.id)}`, { method: "DELETE" }));
      show("provider-template-status", `Removed the template ${item.name}.`);
    } catch (error) {
      show("provider-template-error", error.message);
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
    busy = true;
    saveButton.disabled = true;
    show("provider-template-error");
    try {
      await request("/api/provider-templates", { body: { name, baseUrl } });
      form.reset();
      await load();
      show("provider-template-status", `Saved the template ${name}. Choose it in the New core wizard.`);
    } catch (error) {
      show("provider-template-error", error.message);
    } finally {
      busy = false;
      saveButton.disabled = false;
    }
  });

  document.addEventListener("mode-change", () => {
    if (mode === "settings-view") load();
  });
  document.addEventListener("provider-templates-reload", load);
  window.addEventListener("focus", () => { if (mode === "settings-view") load(); });
  load();
})();

"use strict";

(() => {
  const writer = element("memory-processing-writer");
  const reviewer = element("memory-processing-reviewer");
  const enabled = element("memory-processing-enabled");
  const review = element("memory-processing-review");
  const location = element("memory-processing-location");
  const sshHost = element("memory-processing-ssh-host");
  const dialog = element("memory-processing-dialog");
  let view;
  let settings;
  let busy = false;
  let dirty = false;
  let loading = false;
  let currentRevision;

  function endpoint(scope = view) {
    return `${scope.base}/memory-settings`;
  }

  function cardOption(id, label) {
    const option = document.createElement("option");
    option.value = id;
    option.textContent = label;
    return option;
  }

  function fields() {
    return {
      enabled: enabled.checked,
      writerPresetId: writer.value || null,
      reviewEnabled: review.checked,
      reviewerPresetId: reviewer.value || null,
      processingHost: location.value === "ssh" ? { kind: "ssh", host: sshHost.value.trim() } : null,
    };
  }

  function selectedCards() {
    const { presets, assignments } = window.coreSettingsCatalog();
    const writerId = writer.value || assignments.conversation;
    return [
      presets.find(({ id }) => id === writerId),
      presets.find(({ id }) => id === (reviewer.value || writerId)),
    ];
  }

  function coreDescription(card) {
    if (!card) return "Choose a saved core card for this role.";
    const runtime = runtimeOptions.find(({ id }) => id === card.runtimeId);
    const model = card.model || runtime?.model;
    const provider = card.provider === "chatgpt-plan" ? "OpenAI" : runtime?.modelProvider || runtime?.name;
    const authorization = card.provider === "chatgpt-plan" ? "ChatGPT plan sign-in"
      : runtime?.family === "oh-my-pi" && runtime.endpoint ? "No provider credentials" : "Runtime credentials";
    return [card.name, model, provider, authorization, card.effort ? `${card.effort} effort` : ""].filter(Boolean).join(" · ");
  }

  function renderCardChoices() {
    const { presets } = window.coreSettingsCatalog();
    for (const [field, label, saved] of [
      [writer, "Use conversation core", settings?.writerPresetId],
      [reviewer, "Use writer core", settings?.reviewerPresetId],
    ]) {
      const selected = dirty ? field.value : saved || "";
      field.replaceChildren(cardOption("", label), ...presets.map(({ id, name }) => cardOption(id, name)));
      if (selected && !presets.some(({ id }) => id === selected)) {
        field.append(cardOption(selected, "Unavailable core"));
      }
      field.value = selected;
    }
    renderFields();
  }

  function renderFields() {
    const useSsh = location.value === "ssh";
    element("memory-processing-ssh-row").hidden = !useSsh;
    sshHost.required = useSsh;
    writer.disabled = !enabled.checked;
    review.disabled = !enabled.checked;
    reviewer.disabled = !enabled.checked || !review.checked;
    const [selectedWriter, selectedReviewer] = selectedCards();
    show("memory-writer-core-details", enabled.checked ? coreDescription(selectedWriter) : "");
    show("memory-reviewer-core-details", enabled.checked && review.checked ? coreDescription(selectedReviewer) : "");
    element("memory-processing-fields").disabled = busy || !settings;
    // Pending destination approval is a notice, never a gate: Save is enabled
    // whenever there are edits, and the approval surface is offered on save.
    const saveButton = element("memory-processing-save");
    saveButton.disabled = busy || !settings || !dirty;
    element("memory-processing-reload").disabled = busy || loading;
  }

  function renderStatus() {
    const { roles = {}, counts = {}, enabled: running } = settings || {};
    const pending = [
      [counts.queued, "queued"], [counts.review, "in review"], [counts.blocked, "blocked"],
      [counts.failed, "failed"], [counts.ready, "awaiting storage"], [counts.stored, "stored"], [counts.discarded, "discarded"],
    ].filter(([total]) => total).map(([total, label]) => `${total} ${label}`);
    const destinations = [];
    if (running) {
      for (const [key, label] of [["writer", "Writer"], ["reviewer", "Reviewer"]]) {
        const role = roles[key];
        if (role?.error) destinations.push(`${label} unavailable. ${role.error}`);
        else if (role?.requiresConsent && !role.approved) destinations.push(`${label} needs permission to use ${role.label}.`);
      }
    }
    const state = settings ? running ? "Memory creation is enabled." : "Memory creation is off." : "";
    show("memory-processing-status", [state, pending.join(" · "), ...destinations].filter(Boolean).join(" "));
    const retry = element("memory-processing-retry");
    retry.hidden = !counts.failed && !counts.blocked;
    retry.disabled = busy || !running;
  }

  function loadFields(saved) {
    enabled.checked = saved.enabled;
    review.checked = saved.reviewEnabled;
    location.value = saved.processingHost?.kind === "ssh" ? "ssh" : "local";
    sshHost.value = saved.processingHost?.host || "";
    currentRevision = saved.revision;
    renderCardChoices();
  }

  function apply(saved, { preserve = false } = {}) {
    settings = saved;
    if (!preserve) {
      dirty = false;
      loadFields(saved);
    }
    renderStatus();
  }

  async function load() {
    if (!view || loading || busy) return;
    const scope = view;
    loading = true;
    if (!settings) show("memory-processing-status", "Loading memory settings…");
    try {
      const saved = await request(endpoint(scope), { signal: scope.controller.signal });
      if (view !== scope) return;
      apply(saved, { preserve: dirty });
    } catch (error) {
      if (view === scope) {
        show("memory-processing-error", error.message);
        if (!settings) renderStatus();
      }
    } finally {
      if (view === scope) {
        loading = false;
        renderFields();
      }
    }
  }

  function approve(roles) {
    const destinations = element("memory-processing-destinations");
    destinations.replaceChildren(...roles.map(([name, role]) => {
      const item = document.createElement("li");
      item.textContent = `${name === "writer" ? "Writer" : "Reviewer"} · ${role.label}`;
      return item;
    }));
    dialog.returnValue = "";
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "allow"), { once: true });
      dialog.showModal();
    });
  }

  async function save(scope, draft, { review = true } = {}) {
    if (busy || view !== scope) return false;
    busy = true;
    show("memory-processing-error");
    renderFields();
    try {
      const preview = await request(`${endpoint(scope)}/preview`, { body: draft, signal: scope.controller.signal });
      if (view !== scope) return false;
      // Destinations that still need permission are offered for review, but the
      // answer never gates the save: declining just leaves them unapproved and
      // the server surfaces the notice.
      const waiting = Object.entries(preview.roles || {}).filter(([, role]) =>
        role?.requiresConsent && !role.approved && role.binding);
      const approvals = review && waiting.length && await approve(waiting)
        ? Object.fromEntries(waiting.map(([key, role]) => [key, role.binding]))
        : {};
      const saved = await request(endpoint(scope), {
        method: "PUT", body: { ...draft, approvals },
      });
      if (view === scope) apply(saved);
      return true;
    } finally {
      if (view === scope) {
        busy = false;
        renderFields();
        renderStatus();
      }
    }
  }

  window.configureSetupMemory = async (scope) => {
    const state = await request(endpoint(scope), { signal: scope.controller.signal });
    return save(scope, {
      enabled: true, writerPresetId: null, reviewEnabled: false,
      reviewerPresetId: null, processingHost: null, revision: state.revision,
    }, { review: false });
  };

  function syncScope() {
    if (view === activeView) return;
    view = activeView;
    settings = null;
    busy = false;
    loading = false;
    dirty = false;
    if (dialog.open) dialog.close();
    renderFields();
    renderStatus();
    if (view && mode === "settings-view") load();
  }

  const form = element("memory-processing-form");
  form.addEventListener("input", () => {
    dirty = true;
    renderFields();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!view || !settings) return;
    try {
      await save(view, { ...fields(), revision: currentRevision });
    } catch (error) {
      show("memory-processing-error", error.message);
    }
  });
  element("memory-processing-reload").addEventListener("click", () => {
    if (dirty && !window.confirm("Discard unsaved memory settings and reload?")) return;
    dirty = false;
    show("memory-processing-error");
    load();
  });
  element("memory-processing-retry").addEventListener("click", async () => {
    if (!view || busy) return;
    const scope = view;
    busy = true;
    renderStatus();
    show("memory-processing-error");
    try {
      const saved = await request(`${endpoint(scope)}/retry`, { body: {} });
      if (view === scope) apply(saved, { preserve: dirty });
    } catch (error) {
      if (view === scope) show("memory-processing-error", error.message);
    } finally {
      if (view === scope) {
        busy = false;
        renderStatus();
      }
    }
  });
  document.addEventListener("mycelium-change", syncScope);
  document.addEventListener("mode-change", () => { if (mode === "settings-view") load(); });
  document.addEventListener("core-settings-catalog-change", renderCardChoices);
  window.addEventListener("focus", () => { if (mode === "settings-view") load(); });
  window.setInterval(() => {
    const counts = settings?.counts;
    if (mode === "settings-view" && !document.hidden && (counts?.queued || counts?.review || counts?.ready)) {
      load();
    }
  }, 8000);
  syncScope();
})();

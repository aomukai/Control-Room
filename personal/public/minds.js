"use strict";

(function () {
  const mindsDialog = element("minds-dialog");
  const anomaliesDialog = element("mind-anomalies-dialog");
  const restoreDialog = element("mind-restore-dialog");
  const restoreForm = element("mind-restore-form");
  const restoreName = element("mind-restore-name");
  const addDialog = element("mind-add-dialog");
  const addForm = element("mind-add-form");
  const addName = element("mind-add-name");
  const addButton = element("mind-add-submit");

  let pendingSwitch = null;
  let currentAnomalies = [];
  let restoring = null;
  let adding = false;

  const anomalyLabels = {
    unregistered: "Old memory store, not registered as a mind",
    orphan: "Memory store file on disk with no catalog entry",
    missing: "Registered mind, but its memory file is missing",
    invalid: "File could not be opened as a memory store",
    volume: "Storage or identity unavailable. Reconnect the original storage or review the binding.",
  };
  const createdFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "long" });

  function mindMeta(mind) {
    const parts = [];
    if (Number.isFinite(mind.memoryCount)) {
      const count = mind.memoryCount.toLocaleString();
      let summary = `${count} ${mind.memoryCount === 1 ? "memory" : "memories"}`;
      const breakdown = mind.memoryBreakdown || {};
      const detail = [];
      if (Number.isFinite(breakdown.generated) && breakdown.generated > 0) {
        detail.push(`${breakdown.generated.toLocaleString()} generated`);
      }
      if (Number.isFinite(breakdown.conversation) && breakdown.conversation > 0) {
        detail.push(`${breakdown.conversation.toLocaleString()} conversation`);
      }
      if (Number.isFinite(breakdown.other) && breakdown.other > 0) {
        detail.push(`${breakdown.other.toLocaleString()} other`);
      }
      if (detail.length) summary += ` (${detail.join(" · ")})`;
      parts.push(summary);
    }
    if (mind.createdAt) {
      const date = new Date(mind.createdAt);
      if (Number.isFinite(date.getTime())) parts.push(`Created ${createdFormat.format(date)}`);
    }
    return parts.join(" · ");
  }

  function itemInfo(name, meta) {
    const info = document.createElement("div");
    info.className = "mind-item-info";
    const title = document.createElement("div");
    title.className = "mind-item-name";
    title.textContent = name;
    const detail = document.createElement("div");
    detail.className = "mind-item-meta";
    detail.textContent = meta;
    info.append(title, detail);
    return info;
  }

  function actionButton(label, onClick, primary = false) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    if (primary) button.className = "primary";
    button.addEventListener("click", () => { void onClick(); });
    return button;
  }

  function renderMinds(minds) {
    const list = element("minds-list");
    list.replaceChildren();
    for (const mind of minds) {
      const name = mind.identity?.name || mind.name || "Unnamed mind";
      const item = document.createElement("li");
      item.className = "mind-item" + (mind.active ? " current" : "");
      const actions = document.createElement("div");
      actions.className = "mind-item-actions";
      if (mind.active) {
        const current = document.createElement("span");
        current.className = "mind-item-current";
        current.textContent = "Current";
        actions.append(current);
      } else {
        actions.append(actionButton("Switch", () => requestSwitch(mind)));
      }
      const info = itemInfo(name, mindMeta(mind));
      info.querySelector(".mind-item-meta").title = `Mind ID: ${mind.id}`;
      item.append(info, actions);
      list.append(item);
    }
  }

  async function refreshMinds() {
    show("minds-error");
    show("minds-status", "Loading minds…");
    try {
      const data = await request("/api/minds");
      renderMinds(data.minds || []);
      show("minds-status");
    } catch (error) {
      show("minds-status");
      show("minds-error", error.message);
    }
  }

  async function openMindsDialog() {
    pendingSwitch = null;
    show("minds-error");
    if (!mindsDialog.open) mindsDialog.showModal();
    await refreshMinds();
  }

  function openNewMindDialog() {
    if (mindsDialog.open) mindsDialog.close();
    if (anomaliesDialog.open) anomaliesDialog.close();
    if (restoreDialog.open) restoreDialog.close();
    show("mind-add-error");
    addName.value = "";
    if (!addDialog.open) addDialog.showModal();
    addName.focus();
  }

  async function attemptSwitch() {
    if (!pendingSwitch) return;
    try {
      await request("/api/minds/switch", { body: { id: pendingSwitch.id } });
      window.location.reload();
    } catch (error) {
      if (error.status === 409 && Array.isArray(error.data?.anomalies)) {
        showAnomalies(error.data.anomalies);
        return;
      }
      pendingSwitch = null;
      if (!mindsDialog.open) mindsDialog.showModal();
      show("minds-error", error.message);
    }
  }

  async function requestSwitch(mind) {
    pendingSwitch = mind;
    await attemptSwitch();
  }

  function renderAnomalies() {
    const list = element("mind-anomalies-list");
    list.replaceChildren();
    for (const anomaly of currentAnomalies) {
      const item = document.createElement("li");
      item.className = "mind-item";
      const name = anomaly.name || "Unnamed memory store";
      const meta = [anomalyLabels[anomaly.kind] || anomaly.kind, anomaly.id, anomaly.path, anomaly.error].filter(Boolean).join(" · ");
      const actions = document.createElement("div");
      actions.className = "mind-item-actions";
      if (anomaly.kind === "unregistered" && anomaly.hasStore) {
        actions.append(actionButton("Restore", () => openRestore(anomaly)));
      }
      actions.append(actionButton("Delete", () => deleteAnomaly(anomaly)));
      item.append(itemInfo(name, meta), actions);
      list.append(item);
    }
  }

  function showAnomalies(anomalies) {
    currentAnomalies = anomalies;
    show("mind-anomalies-error");
    renderAnomalies();
    if (mindsDialog.open) mindsDialog.close();
    if (!anomaliesDialog.open) anomaliesDialog.showModal();
  }

  async function resumeAfterResolution() {
    if (pendingSwitch) {
      await attemptSwitch();
      return;
    }
    await openMindsDialog();
  }

  async function deleteAnomaly(anomaly) {
    const label = anomalyLabels[anomaly.kind] || anomaly.kind;
    const detail = anomaly.path || anomaly.id;
    if (!window.confirm(`Delete ${label} “${detail}”? This removes the leftover memory store and cannot be undone.`)) return;
    show("mind-anomalies-error");
    try {
      await request("/api/minds/delete", {
        body: anomaly.path ? { id: anomaly.id, path: anomaly.path } : { id: anomaly.id },
      });
      currentAnomalies = currentAnomalies.filter((item) => item !== anomaly);
      if (!currentAnomalies.length) {
        if (anomaliesDialog.open) anomaliesDialog.close();
        await resumeAfterResolution();
      } else {
        renderAnomalies();
        if (!anomaliesDialog.open) anomaliesDialog.showModal();
      }
    } catch (error) {
      show("mind-anomalies-error", error.message);
    }
  }

  function openRestore(anomaly) {
    restoring = anomaly;
    show("mind-restore-error");
    show("mind-restore-description",
      `${anomalyLabels[anomaly.kind] || anomaly.kind} · ${anomaly.id}`);
    restoreName.value = anomaly.name || "";
    if (anomaliesDialog.open) anomaliesDialog.close();
    if (!restoreDialog.open) restoreDialog.showModal();
    restoreName.focus();
  }

  async function submitRestore(event) {
    event.preventDefault();
    if (!restoring) return;
    const name = restoreName.value.trim();
    if (!name) {
      show("mind-restore-error", "Enter a name.");
      restoreName.focus();
      return;
    }
    show("mind-restore-error");
    element("mind-restore-submit").disabled = true;
    try {
      await request("/api/minds/restore", { body: { id: restoring.id, name } });
      const id = restoring.id;
      restoring = null;
      if (restoreDialog.open) restoreDialog.close();
      currentAnomalies = currentAnomalies.filter((item) => item.id !== id);
      if (!currentAnomalies.length) {
        if (anomaliesDialog.open) anomaliesDialog.close();
        await resumeAfterResolution();
      } else {
        renderAnomalies();
        if (!anomaliesDialog.open) anomaliesDialog.showModal();
      }
    } catch (error) {
      show("mind-restore-error", error.message);
    } finally {
      element("mind-restore-submit").disabled = false;
    }
  }

  async function submitAdd(event) {
    event.preventDefault();
    if (adding) return;
    const name = addName.value.trim();
    if (!name) {
      show("mind-add-error", "Enter a name.");
      addName.focus();
      return;
    }
    adding = true;
    addButton.disabled = true;
    show("mind-add-error");
    try {
      const mind = await request("/api/minds", { body: { name } });
      addName.value = "";
      if (addDialog.open) addDialog.close();
      await openMindsDialog();
      show("minds-status", `Added “${mind.identity?.name || mind.name}”. Switch to it when ready.`);
    } catch (error) {
      show("mind-add-error", error.message);
      addName.focus();
    } finally {
      adding = false;
      addButton.disabled = false;
    }
  }

  element("mind-brand").addEventListener("click", () => { void openMindsDialog(); });
  element("btn-new-mind").addEventListener("click", openNewMindDialog);
  element("minds-close").addEventListener("click", () => mindsDialog.close());
  addForm.addEventListener("submit", (event) => { void submitAdd(event); });
  element("mind-add-cancel").addEventListener("click", () => {
    if (addDialog.open) addDialog.close();
  });
  restoreForm.addEventListener("submit", (event) => { void submitRestore(event); });
  element("mind-restore-cancel").addEventListener("click", () => {
    restoring = null;
    if (restoreDialog.open) restoreDialog.close();
    if (currentAnomalies.length) {
      renderAnomalies();
      if (!anomaliesDialog.open) anomaliesDialog.showModal();
    } else {
      void openMindsDialog();
    }
  });
  element("mind-anomalies-cancel").addEventListener("click", () => {
    pendingSwitch = null;
    if (anomaliesDialog.open) anomaliesDialog.close();
  });
})();

"use strict";

// Mycelium & Storage settings (contract docs/architecture/MYCELIUM-STORAGE-CONTRACT.md §8).
// One section, four panels: the registered minds, the backup policy and
// archives, the managed runtime files, and the relocated Memories surface.
// Every action maps to the host routes in §5.3; no second policy lives here.
(() => {
  const tabs = Array.from(document.querySelectorAll("[data-storage-tab]"));
  const stampFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
  const stateLabels = {
    active: "Active", resumable: "Resumable", retained: "Retained", inactive: "Inactive",
  };
  let selected = "minds";
  let revision = 0;
  let readOnly = true;
  let setup = false;
  let loadingRuntime = false;

  const panel = (name) => element(`storage-panel-${name}`);

  function amount(value) {
    if (!Number.isFinite(value) || value <= 0) return "0 B";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let size = value;
    let index = 0;
    while (size >= 1024 && index < units.length - 1) {
      size /= 1024;
      index += 1;
    }
    return `${index && size < 10 ? size.toFixed(1) : Math.round(size)} ${units[index]}`;
  }

  function stamp(value) {
    if (!value) return "Never";
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? String(value) : stampFormat.format(parsed);
  }

  function status(id, message, error = false) {
    const target = element(id);
    if (!target) return;
    target.textContent = message;
    target.classList.toggle("error", error);
    target.classList.toggle("status", !error);
  }

  function clear(id) {
    if (element(id)) element(id).textContent = "";
  }

  function action(label, run, primary = false) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    if (primary) button.className = "primary";
    button.addEventListener("click", () => void run(button));
    return button;
  }

  function row(className = "storage-row") {
    const item = document.createElement("li");
    item.className = className;
    return item;
  }

  function heading(name, badges = []) {
    const head = document.createElement("div");
    head.className = "storage-row-head";
    const title = document.createElement("h3");
    title.textContent = name;
    head.append(title);
    for (const [label, modifier] of badges) {
      head.append(badge(label, modifier));
    }
    return head;
  }

  function badge(label, modifier = "") {
    const span = document.createElement("span");
    span.className = modifier ? `storage-badge ${modifier}` : "storage-badge";
    span.textContent = label;
    return span;
  }

  function line(text, className = "status") {
    const p = document.createElement("p");
    p.className = className;
    p.textContent = text;
    return p;
  }

  async function copyPath(value) {
    try {
      await navigator.clipboard.writeText(value);
      status("storage-summary", "Path copied.");
    } catch {
      status("storage-summary", value);
    }
  }

  // --- Mycelia ---------------------------------------------------------------

  function renderRoots(data) {
    const roots = data.roots || {};
    const volume = data.volume || {};
    const bits = [`Mycelium: ${roots.mycelium || "not configured"}`];
    if (roots.legacy) bits.push("shared with the data root (legacy layout)");
    bits.push(`Data: ${roots.data}`);
    if (volume.ok) bits.push("Volume identity checked");
    if (!volume.ok) bits.push(`Unavailable: ${volume.error || "the folder did not respond"}`);
    status("storage-roots", bits.join(" · "), !volume.ok);
    const journal = (data.journal || []).map((entry) =>
      `${entry.operation} · ${entry.mind} · ${entry.state === "done" ? "complete" : "interrupted, recovery required (" + entry.state + ")"} · ${stamp(entry.updated)}`);
    for (const marker of data.incompleteSetup || []) journal.push(`Incomplete setup · ${marker} · retained for review`);
    status("storage-journal", journal.join(" | ") || "No recorded migration or restore.");
  }

  function renderMinds(minds) {
    const active = minds.filter((mind) => mind.active).length;
    status("storage-summary", minds.length
      ? `${minds.length} registered ${minds.length === 1 ? "mind" : "minds"} · ${active} active.`
      : "No minds registered yet.");
    element("storage-minds").replaceChildren(...minds.map(mindRow));
  }

  function mindRow(mind) {
    const item = row();
    const badges = [];
    if (mind.active) badges.push(["Active", "is-active"]);
    badges.push([mind.layout === "manifest" ? "Mycelium directory" : "Legacy layout", ""]);
    item.append(heading(mind.name || "(unnamed)", badges));
    const path = document.createElement("code");
    path.className = "storage-path";
    path.textContent = mind.path;
    item.append(path);
    const notes = [mind.available ? amount(mind.bytes) : "Size unknown", `Mind ${mind.id}`,
      `Identity ${mind.identity?.id || "unbound"}`, mind.manifest ? "Manifest verified" : ""].filter(Boolean);
    if (!mind.available) notes.push(mind.problem || "Unavailable — check the Mycelium folder");
    if (mind.leftover) notes.push(`Pre-migration copy kept at ${mind.leftover}`);
    item.append(line(notes.join(" · ")));
    const actions = document.createElement("div");
    actions.className = "actions";
    if (!readOnly && !setup && !mind.active && mind.available) actions.append(action("Make active", () => switchMind(mind)));
    if (mind.layout === "manifest") actions.append(line("Relocation disabled."));
    else {
      actions.append(line("Migration disabled. Estimates require an active mind and separate folder."));
      if (!readOnly && mind.active && mind.available) actions.append(action("Preview migration", () => migrate(mind)));
    }
    actions.append(action("Copy path", () => copyPath(mind.path)));
    item.append(actions);
    return item;
  }

  async function switchMind(mind) {
    try {
      await request("/api/minds/switch", { body: { id: mind.id } });
      window.location.reload();
    } catch (error) {
      status("storage-error", error.message, true);
    }
  }

  async function migrate(mind) {
    clear("storage-error");
    try {
      status("migration-plan", "Checking migration prerequisites…");
      const plan = await request("/api/storage/migrate", { body: { mind: mind.id, dryRun: true } });
      const reason = plan.conflict ? "Destination conflict" : !plan.sufficient ? "Insufficient space"
        : plan.resuming ? "Interrupted, recovery required" : "Space check passed";
      status("migration-plan", `${reason}. Execution disabled. ${plan.source} → ${plan.target} · ` +
        `Required ${amount(plan.requiredBytes)} · available ${amount(plan.freeBytes)} · archive ${plan.archive} · backups ${plan.backup}`);
    } catch (error) {
      status("migration-plan", error.message, true);
    }
  }

  async function discover() {
    const path = element("storage-root-path").value.trim();
    const list = element("storage-discovery");
    list.replaceChildren();
    status("storage-root-status", "Checking direct children only…");
    try {
      const { candidates } = await request("/api/storage/discover", { body: path ? { path } : {} });
      for (const candidate of candidates) {
        const item = row();
        item.append(heading(candidate.identity?.name || "Unidentified store"),
          line([candidate.path, candidate.id, candidate.identity?.id, candidate.status, candidate.error].filter(Boolean).join(" · ")));
        list.append(item);
      }
      status("storage-root-status", candidates.length
        ? "Preview only. Reopen the original installation data folder to use registered identities. Foreign ownership transfer is disabled."
        : "No additional candidates found. Only registered stores can be selected during setup.");
    } catch (error) {
      status("storage-root-status", error.message, true);
    }
  }

  async function checkRoot(dryRun) {
    const path = element("storage-root-path").value.trim();
    if (!path) {
      status("storage-root-status", "Enter the folder that will hold the Mycelium minds.", true);
      return;
    }
    try {
      if (!dryRun && !window.confirm(`Use ${path} for new minds? Existing stores will not move.`)) return;
      clear("migration-plan");
      const plan = await request("/api/storage/root", { body: { path, dryRun: Boolean(dryRun) } });
      const notes = [`Takes ${plan.myceliumRoot}${plan.legacy ? " (the data root, legacy layout)" : ""}.`];
      if (plan.filesystem) notes.push(plan.filesystem);
      if (plan.freeBytes != null) notes.push(`Free space: ${amount(plan.freeBytes)}.`);
      if (plan.mindsToMigrate.length) notes.push(`Relocation blocked for registered minds: ${plan.mindsToMigrate.join(", ")}.`);
      if (plan.changed) {
        element("storage-root-path").value = "";
        status("storage-root-status", `Using ${plan.myceliumRoot}.`);
        document.dispatchEvent(new CustomEvent("mycelium-change"));
        await loadStorage();
      } else {
        status("storage-root-status", `${plan.dryRun ? "Check" : "No change"}: ${notes.join(" ")}`);
      }
    } catch (error) {
      status("storage-root-status", error.message, true);
    }
  }

  // --- Backups ---------------------------------------------------------------

  function fill(id, value) {
    const input = element(id);
    if (!input || document.activeElement === input) return;
    input.value = value == null ? "" : String(value);
  }

  function renderBackups(backups, schedule) {
    const policy = backups.policy || {};
    fill("backup-root", policy.root);
    element("backup-root").dataset.saved = policy.root;
    fill("backup-interval", policy.intervalHours);
    fill("backup-retention", policy.retention);
    const notes = [policy.external
      ? "Archives go to the folder you chose."
      : "Archives go to the Mycelium directory's backups folder."];
    notes.push("Use a separate physical drive. Drive independence is unverified. Clear the destination to reset to the default.");
    if (policy.available === false) notes.push(policy.error || "Backup destination unavailable.");
    else notes.push(policy.verified ? "Destination identity checked." : "Destination not yet enrolled.");
    element("backup-now").disabled = readOnly || policy.available === false || !(backups.minds || []).some(m => m.available && !m.destinationError);
    if (backups.manualOnly) notes.push("Only manual backups are available. Scheduling, retention and restore are suspended.");
    else notes.push(`Latest ${policy.retention} verified archives are kept per mind.`);
    notes.push(`Next sweep: ${schedule && schedule.nextDue ? stamp(schedule.nextDue) : "not scheduled"}.`);
    if (schedule && schedule.lastError) notes.push(`Last error: ${schedule.lastError}`);
    status("backup-policy", notes.join(" "), policy.available === false || Boolean(schedule && schedule.lastError));
    element("backup-minds").replaceChildren(...(backups.minds || []).map((mind) => backupRow(mind, policy.available !== false)));
  }

  function backupRow(mind, available) {
    const item = row();
    item.append(heading(mind.name || "(unnamed)", [
      mind.verified ? [`${mind.verified} verified`, ""] : ["No verified archive", "is-warning"],
    ]));
    item.append(line(`Destination: ${mind.destination}`));
    item.append(line(`Newest usable routine backup · ${stamp(mind.lastBackup)}`));
    const attempt = mind.lastAttempt;
    if (attempt) item.append(line(`Last ${attempt.kind} attempt · ${stamp(attempt.started)} · ${attempt.state}`));
    if (mind.destinationError) item.append(line(mind.destinationError, "error"));
    if (mind.problem) item.append(line(mind.problem, "error"));
    for (const archive of mind.archives || []) {
      const state = archive.available ? "Digest checked" : "Unavailable or digest mismatch";
      item.append(line(`${stamp(archive.created)} · ${archive.kind} · ${state} · ${archive.path}`));
    }
    const archives = (mind.archives || []).filter((archive) => archive.verified && archive.available
      && archive.kind !== "pre-restore" && archive.kind !== "migration-archive");
    const actions = document.createElement("div");
    actions.className = "actions";
    if (archives.length) {
      const picker = document.createElement("select");
      picker.setAttribute("aria-label", `Verified archives for ${mind.name}`);
      for (const archive of archives) {
        const option = document.createElement("option");
        option.value = archive.path;
        option.textContent = `${stamp(archive.created)} · ${amount(archive.bytes)}`;
        picker.append(option);
      }
      const digest = line("");
      const showDigest = () => {
        digest.textContent = `Keep this SHA-256 separately for recovery: ${archives[picker.selectedIndex].sha256}`;
      };
      picker.addEventListener("change", showDigest);
      showDigest();
      item.append(digest);
      actions.append(picker);

    }
    if (!readOnly && available && mind.available && !mind.destinationError) actions.append(action("Back up now", (button) => backupMind(mind, button)));
    item.append(actions);
    return item;
  }

  async function backupMind(mind, button) {
    button.disabled = true;
    clear("backup-error");
    status("backup-status", `Backing up ${mind.name}…`);
    try {
      const result = await request("/api/storage/backups", { body: { action: "backup", mind: mind.id } });
      status("backup-status", `Backed up ${mind.name}: ${result.path}.`);
      await loadStorage();
    } catch (error) {
      clear("backup-status");
      status("backup-error", error.message, true);
    } finally {
      button.disabled = false;
    }
  }

  async function savePolicy() {
    clear("backup-error");
    try {
      const body = {
        root: element("backup-root").value.trim(),
        intervalHours: Number.parseInt(element("backup-interval").value, 10),
        retention: Number.parseInt(element("backup-retention").value, 10),
      };
      if (body.root && body.root === element("backup-root").dataset.saved) delete body.root;
      if (!Number.isFinite(body.intervalHours)) delete body.intervalHours;
      if (!Number.isFinite(body.retention)) delete body.retention;
      await request("/api/storage/backups", { body });
      status("backup-status", "Backup policy saved.");
      await loadStorage();
    } catch (error) {
      clear("backup-status");
      status("backup-error", error.message, true);
    }
  }

  async function backupAll(button) {
    button.disabled = true;
    clear("backup-error");
    status("backup-status", "Backing up every mind…");
    try {
      const result = await request("/api/storage/backups", { body: { action: "backup" } });
      const done = (result.backups || []).filter((item) => item.path).length;
      const failures = result.backups.filter(item => !item.path);
      if (failures.length) status("backup-error", failures.map(item => `${item.mind} · ${item.error}`).join(" | "), true);
      status("backup-status", `Wrote ${done} verified ${done === 1 ? "archive" : "archives"}.`);
      await loadStorage();
    } catch (error) {
      clear("backup-status");
      status("backup-error", error.message, true);
    } finally {
      button.disabled = false;
    }
  }

  // --- Runtime files ---------------------------------------------------------

  function renderRuntime(items, note = "") {
    const counts = { active: 0, resumable: 0, retained: 0, inactive: 0 };
    for (const item of items) counts[item.state] = (counts[item.state] || 0) + 1;
    const summary = items.length
      ? `${items.length} managed items · ${counts.active} active · ${counts.resumable} resumable · ` +
        `${counts.retained} retained · ${counts.inactive} inactive.`
      : "No managed runtime files.";
    status("runtime-summary", note ? `${note} ${summary}` : summary);
    element("runtime-items").replaceChildren(...items.map(runtimeRow));
    element("runtime-delete").disabled = true;
  }

  function runtimeRow(item) {
    const entry = row();
    const label = document.createElement("label");
    label.className = "storage-check";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.value = item.id;
    box.disabled = true;
    label.append(box, document.createTextNode(item.id));
    entry.append(label);
    const notes = [stateLabels[item.state] || item.state, amount(item.bytes)];
    if (item.mind) notes.push(`mind ${item.mind}`);
    if (item.task) notes.push(`task ${item.task}`);
    notes.push(`last used ${stamp(item.used)}`);
    if (item.reason) notes.push(item.reason);
    entry.append(line(notes.join(" · "), item.deletable ? "status" : "status storage-retained"));
    return entry;
  }

  async function loadRuntime() {
    if (loadingRuntime) return;
    loadingRuntime = true;
    clear("runtime-error");
    try {
      const data = await request("/api/storage/runtime");
      renderRuntime(data.items || []);
    } catch (error) {
      element("runtime-items").replaceChildren();
      clear("runtime-summary");
      status("runtime-error", error.message, true);
    } finally {
      loadingRuntime = false;
    }
  }

  // --- Loading and selection -------------------------------------------------

  async function loadStorage() {
    const current = ++revision;
    try {
      const data = await request("/api/storage");
      if (revision !== current) return;
      readOnly = data.readOnly === true;
      for (const id of ["storage-root-form", "backup-policy-form", "storage-manage-minds"]) {
        element(id).hidden = readOnly || (setup && id === "storage-manage-minds");
      }
      element("storage-root-save").disabled = data.minds.some(m => m.layout === "manifest") || !data.volume.ok;
      renderRoots(data);
      renderMinds(data.minds || []);
      renderBackups(data.backups || {}, data.schedule || null);
      clear("storage-error");
      if (element("backup-error").dataset.load) clear("backup-error");
      delete element("backup-error").dataset.load;
    } catch (error) {
      if (revision !== current) return;
      for (const id of ["storage-minds", "backup-minds"]) element(id).replaceChildren();
      for (const id of ["storage-roots", "storage-summary", "backup-policy", "storage-journal", "migration-plan"]) clear(id);
      for (const id of ["storage-root-form", "backup-policy-form", "storage-manage-minds"]) element(id).hidden = true;
      element("backup-error").dataset.load = "1";
      for (const id of ["storage-error", "backup-error"]) status(id, error.message, true);
    }
  }

  function select(name, { focus = false } = {}) {
    if (!panel(name) || (setup && !["minds", "backups"].includes(name))) return;
    selected = name;
    for (const button of tabs) {
      const on = button.dataset.storageTab === name;
      button.setAttribute("aria-selected", String(on));
      button.classList.toggle("is-active", on);
      button.tabIndex = on ? 0 : -1;
      panel(button.dataset.storageTab).hidden = !on;
    }
    element("storage-settings").scrollIntoView?.({ block: "start" });
    if (focus) tabs.find((button) => button.dataset.storageTab === name)?.focus();
    if (name === "runtime") void loadRuntime();
    else void loadStorage();
    document.dispatchEvent(new CustomEvent("storage-panel-change", { detail: { name } }));
  }

  window.selectStoragePanel = (name, options) => select(name, options);
  window.storagePanelActive = (name) => Boolean(panel(name)) && !element("settings-view").hidden && !panel(name).hidden;
  window.refreshStorage = () => (selected === "runtime" ? loadRuntime() : loadStorage());

  for (const button of tabs) {
    button.addEventListener("click", () => select(button.dataset.storageTab));
    button.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const tabs = Array.from(document.querySelectorAll("[data-storage-tab]")).filter(tab => !tab.hidden);
      const index = tabs.indexOf(button);
      const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
        : (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      select(tabs[next].dataset.storageTab, { focus: true });
    });
  }

  const dialog = element("storage-setup-dialog");
  const section = element("storage-settings");
  const parent = section.parentNode;
  const following = section.nextSibling;
  function openSetup() {
    setup = true;
    for (const name of ["runtime", "memories"]) element(`storage-tab-${name}`).hidden = true;
    dialog.append(section);
    dialog.showModal();
    select("minds");
  }
  element("setup-storage").addEventListener("click", openSetup);
  element("setup-storage-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    setup = false;
    parent.insertBefore(section, following);
    for (const name of ["runtime", "memories"]) element(`storage-tab-${name}`).hidden = false;
    select("minds");
  });
  function manage() {
    setMode("settings-view");
    select("minds", { focus: true });
  }
  const upgrade = element("storage-upgrade");
  const noticeKey = "control-room.storage-notice.v1";
  // The notice is acknowledged when the operator opens the destination
  // settings, and only then: dismissing it leaves it due again.
  element("storage-review").addEventListener("click", () => {
    try { localStorage.setItem(noticeKey, "acknowledged"); } catch { /* optional */ }
    upgrade.close();
    manage();
  });
  element("storage-later").addEventListener("click", () => upgrade.close());
  window.addEventListener("hashchange", () => {
    if (window.location.hash === "#storage-settings" && !dialog.open) {
      if (document.body.dataset.hasMind === "true") manage();
      else openSetup();
    }
  });
  window.storageOnboarding = async (mind) => {
    if (window.location.hash === "#storage-settings") return mind ? manage() : openSetup();
    if (!mind) return;
    try {
      if (localStorage.getItem(noticeKey)) return;
      const data = await request("/api/storage");
      if (data.readOnly || !data.minds.some(m => m.layout === "legacy")) return;
      upgrade.showModal();
    } catch { /* Setup remains available through Settings. */ }
  };
  element("storage-discover").addEventListener("click", () => void discover());
  element("storage-root-check").addEventListener("click", () => void checkRoot(true));
  element("storage-root-form").addEventListener("submit", (event) => {
    event.preventDefault();
    void checkRoot(false);
  });
  element("storage-manage-minds").addEventListener("click", () => element("mind-brand").click());
  element("storage-reload").addEventListener("click", () => void loadStorage());
  element("backup-policy-form").addEventListener("submit", (event) => {
    event.preventDefault();
    void savePolicy();
  });
  element("backup-now").addEventListener("click", (event) => void backupAll(event.currentTarget));

  element("runtime-reload").addEventListener("click", () => void loadRuntime());
  document.addEventListener("mode-change", () => {
    if (!element("settings-view").hidden) void (selected === "runtime" ? loadRuntime() : loadStorage());
  });
  document.addEventListener("mycelium-change", () => {
    if (!element("settings-view").hidden) void (selected === "runtime" ? loadRuntime() : loadStorage());
  });
  window.addEventListener("focus", () => {
    if (!element("settings-view").hidden) void (selected === "runtime" ? loadRuntime() : loadStorage());
  });
})();

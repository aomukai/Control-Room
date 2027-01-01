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
  let service = null;
  let backupRoot = "";
  let minds = [];
  let busy = false;
  let checked = "";
  let destination = null;
  let cutover = null;
  let progressTimer = null;
  let progressStart = 0;

  const panel = (name) => element(`storage-panel-${name}`);

  // One relocation at a time. The operation identity is kept in the browser so a
  // reload or a disconnection resumes observing the backend instead of starting
  // a second cutover.
  const PENDING_KEY = "control-room.storage-operation.v1";
  const PROGRESS_PHASES = [
    ["validate", "Destination validation"],
    ["stop", "Finishing active work"],
    ["transfer", "Transferring Mycelium"],
    ["verify", "Verifying database integrity"],
    ["activate", "Activating the new location"],
    ["restart", "Restarting Control Room"],
    ["reconnect", "Reconnecting and reloading the interface"],
  ];
  const PROGRESS_LIMIT = 10 * 60 * 1000;
  const RESUME_WINDOW = 30 * 60 * 1000;

  function read(key, fallback = null) {
    try {
      const raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch {
      return fallback;
    }
  }

  function keep(key, value) {
    try {
      if (value == null) localStorage.removeItem(key);
      else localStorage.setItem(key, JSON.stringify(value));
    } catch {
      // Session storage is optional; the operation record itself is durable in the host.
    }
  }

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
    const bits = [`Mycelium: ${roots.mycelium || "not configured"}`,
      roots.legacy ? "inside the application data folder (legacy layout)" : "independent location"];
    bits.push(`Data: ${roots.data}`);
    bits.push(volume.ok ? "available, volume identity checked"
      : `unavailable: ${volume.error || "the folder did not respond"}`);
    status("storage-roots", bits.join(" · "), !volume.ok);
    status("storage-location-status", roots.legacy
      ? "Your Mycelium lives inside the application data folder. Choose an independent folder to keep it across updates and reinstallations."
      : "Your Mycelium lives in its own folder. Check another folder to move it there, or create a backup first.");
    const journal = (data.journal || []).map((entry) =>
      `${entry.operation} · ${entry.mind} · ${entry.state === "done" ? "complete" : "interrupted, recovery required (" + entry.state + ")"} · ${stamp(entry.updated)}`);
    for (const marker of data.incompleteSetup || []) journal.push(`Incomplete setup · ${marker} · retained for review`);
    status("storage-journal", journal.join(" | ") || "No recorded migration or restore.");
  }

  function renderMinds(rows) {
    minds = rows;
    const active = rows.filter((mind) => mind.active).length;
    status("storage-summary", rows.length
      ? `${rows.length} registered ${rows.length === 1 ? "mind" : "minds"} · ${active} active.`
      : "No minds registered yet.");
    element("storage-minds").replaceChildren(...rows.map(mindRow));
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
    const notes = [mind.available ? amount(mind.bytes) : "Size unknown"];
    if (!mind.available) notes.push(mind.problem || "Unavailable — check the Mycelium folder");
    if (mind.leftover) notes.push(`Pre-migration copy kept at ${mind.leftover}`);
    item.append(line(notes.join(" · ")));
    // Identifiers and the manifest verdict are reference detail: one disclosure
    // below the human-readable size and status line.
    const detail = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Identifiers";
    detail.append(summary);
    detail.append(line([`Mind ${mind.id}`, `Identity ${mind.identity?.id || "unbound"}`,
      mind.manifest ? "Manifest verified" : ""].filter(Boolean).join(" · ")));
    item.append(detail);
    const actions = document.createElement("div");
    actions.className = "actions";
    if (!readOnly && !setup && !mind.active && mind.available) actions.append(action("Make active", () => switchMind(mind)));
    if (mind.layout === "manifest") actions.append(line("Relocated by a storage move."));
    else actions.append(line("Legacy layout. Choose a storage location above to move or convert it."));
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
        ? "Preview only. Connect this folder above to register the minds inside it."
        : "No additional Mycelium minds found in this folder's direct children.");
    } catch (error) {
      status("storage-root-status", error.message, true);
    }
  }

  // The destination is validated without touching anything: a dry run of the
  // root change plus a read-only adoption preview, the two facts the migration
  // dialog needs before it offers to move, back up or connect.
  async function checkLocation() {
    const typed = element("storage-root-path").value.trim();
    clear("storage-root-error");
    if (!typed) {
      status("storage-root-error", "Enter the folder that will hold the Mycelium minds.", true);
      return;
    }
    setBusy(true);
    try {
      const plan = await request("/api/storage/root", { body: { path: typed, dryRun: true } });
      let preview = null;
      try {
        preview = await request("/api/storage/adopt", { body: { path: plan.myceliumRoot } });
      } catch {
        // Optional: an unusable folder is already reported by the plan.
      }
      element("storage-root-path").value = plan.myceliumRoot;
      checked = plan.myceliumRoot;
      destination = { path: plan.myceliumRoot, plan, preview };
      status("storage-root-status", describePlan(plan, preview));
    } catch (error) {
      checked = "";
      destination = null;
      status("storage-root-error", error.message, true);
    } finally {
      setBusy(false);
      refreshMigrate();
    }
  }

  function describePlan(plan, preview) {
    const count = (rows, one, many) => `${rows.length} ${rows.length === 1 ? one : many}`;
    const notes = [plan.exists ? `${plan.myceliumRoot} exists` : `${plan.myceliumRoot} will be created`];
    if (plan.legacy) notes.push("inside the application data folder");
    if (plan.filesystem) notes.push(plan.filesystem);
    if (plan.freeBytes != null) notes.push(`Free space: ${amount(plan.freeBytes)}`);
    if (plan.mindsToRelocate && plan.mindsToRelocate.length) {
      notes.push(`${count(plan.mindsToRelocate, "independent mind", "independent minds")} move with the folder`);
    }
    const found = ((preview && preview.candidates) || []).filter((entry) => entry.valid);
    if (found.length) notes.push(`${count(found, "existing Mycelium mind", "existing Mycelium minds")} found here`);
    return `${notes.join(" · ")}.`;
  }

  // One operation at a time: every submission is refused while one is running.
  function setBusy(state) {
    busy = state;
    for (const id of ["storage-root-check", "storage-discover", "storage-root-browse",
                      "storage-migrate-move", "storage-migrate-backup", "storage-migrate-connect"]) {
      const node = element(id);
      if (node) node.disabled = state;
    }
  }

  function refreshMigrate() {
    const node = element("storage-migrate");
    if (!node) return;
    node.disabled = busy || readOnly || !destination
      || element("storage-root-path").value.trim() !== checked;
  }

  // --- Folder browse ---------------------------------------------------------

  const browseDialog = element("storage-browse-dialog");
  let browsePath = "";
  let browseParent = null;

  async function loadBrowse(path) {
    clear("storage-browse-error");
    try {
      const folder = await request(`/api/folders${path ? `?path=${encodeURIComponent(path)}` : ""}`);
      browsePath = folder.path;
      browseParent = folder.parent;
      status("storage-browse-path", folder.path);
      element("storage-browse-up").disabled = !folder.parent;
      const list = element("storage-browse-list");
      list.replaceChildren();
      if (!folder.entries.length) {
        const empty = document.createElement("li");
        empty.className = "status";
        empty.textContent = "No subfolders here.";
        list.append(empty);
      }
      for (const entry of folder.entries) {
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.className = "tree-item tree-folder";
        button.textContent = entry.name;
        button.addEventListener("click", () => chooseFolder(entry.path));
        item.append(button);
        list.append(item);
      }
    } catch (error) {
      browsePath = "";
      browseParent = null;
      element("storage-browse-up").disabled = true;
      status("storage-browse-error", error.message, true);
    }
  }

  function openBrowse() {
    clear("storage-browse-error");
    browsePath = "";
    browseParent = null;
    browseDialog.showModal();
    void loadBrowse("");
  }

  function chooseFolder(path) {
    element("storage-root-path").value = path;
    checked = "";
    destination = null;
    refreshMigrate();
    browseDialog.close();
  }

  function chooseBrowsed() {
    if (browsePath) chooseFolder(browsePath);
  }

  // --- Move, back up or connect ----------------------------------------------

  function openMigrate() {
    if (!destination || busy) return;
    const target = destination.path;
    const valid = ((destination.preview && destination.preview.candidates) || [])
      .filter((entry) => entry.valid);
    status("storage-migrate-target", `Destination: ${target}`);
    const notes = [];
    if (destination.plan.mindsToRelocate && destination.plan.mindsToRelocate.length) {
      notes.push(`Every registered mind moves with the folder (${destination.plan.mindsToRelocate.length}).`);
    }
    // The plan's own `mindsToMigrate` names the registered minds a plain root
    // switch would refuse to strand; a move relocates those instead. Only the
    // legacy minds are actually converted, and the registered list knows them.
    const legacy = minds.filter((mind) => mind.layout === "legacy");
    if (legacy.length) {
      notes.push(`Legacy ${legacy.length === 1 ? "mind" : "minds"} converted on the way: ` +
        `${legacy.map((mind) => mind.name || mind.id).join(", ")}.`);
    }
    if (valid.length) {
      const held = valid.length === 1 ? "a Mycelium mind" : `${valid.length} Mycelium minds`;
      notes.push(`This folder already holds ${held}. Connect instead of moving if that copy is the one to use.`);
    }
    notes.push(`Create backup writes a verified archive of every mind to ${backupRoot || "the Mycelium backups folder"}, without moving anything.`);
    notes.push(service
      ? `Moving stops and restarts Control Room (${service}); the interface reloads once the backend reports the new location.`
      : "Control Room does not run under a systemd user service here, so it cannot restart itself: move the folder from a terminal instead.");
    status("storage-migrate-notes", notes.join(" "));
    element("storage-migrate-move").hidden = !service;
    element("storage-migrate-move").disabled = !service;
    element("storage-migrate-connect").hidden = !valid.length;
    element("storage-migrate-connect").disabled = !valid.length;
    element("storage-migrate-backup").disabled = !minds.some((mind) => mind.available);
    clear("storage-migrate-error");
    element("storage-migrate-dialog").showModal();
  }

  async function createBackup() {
    if (busy) return;
    element("storage-migrate-dialog").close();
    clear("storage-root-error");
    setBusy(true);
    try {
      const result = await request("/api/storage/backups", { body: { action: "backup" } });
      const rows = result.backups || [];
      const failures = rows.filter((entry) => !entry.path);
      if (failures.length) {
        status("storage-root-error",
          failures.map((entry) => `${entry.mind}: ${entry.error}`).join(" | "), true);
      }
      const done = rows.filter((entry) => entry.path).length;
      status("storage-root-status",
        `Wrote ${done} verified ${done === 1 ? "archive" : "archives"} to ${backupRoot || "the Mycelium backups folder"}.`);
      await loadStorage();
    } catch (error) {
      status("storage-root-error", error.message, true);
    } finally {
      setBusy(false);
      refreshMigrate();
    }
  }

  async function connectExisting() {
    const target = destination && destination.path;
    if (!target || busy) return;
    element("storage-migrate-dialog").close();
    clear("storage-root-error");
    setBusy(true);
    try {
      await request("/api/storage/adopt", { body: { path: target, confirm: true } });
      keep(PENDING_KEY, null);
      document.dispatchEvent(new CustomEvent("mycelium-change"));
      await loadStorage();
      status("storage-root-status", `Connected the existing Mycelium at ${target}.`);
    } catch (error) {
      status("storage-root-error", error.message, true);
    } finally {
      setBusy(false);
      refreshMigrate();
    }
  }

  async function moveMycelium() {
    const target = destination && destination.path;
    if (!target || busy) return;
    element("storage-migrate-dialog").close();
    let prior = null;
    try {
      prior = await request("/api/storage/operation");
    } catch {
      // Without a readable record the launch time still identifies this cutover.
    }
    if (prior && prior.state === "running" && prior.operation === "cutover") {
      // A cutover is already under way — this tab's, another tab's, or one a
      // reload lost track of. Observe it rather than starting a second one.
      beginProgress({ kind: "cutover", target: prior.target, migrate: null,
                      priorStarted: prior.started, started: prior.started,
                      launched: prior.started || new Date().toISOString() });
      cutover.last = prior;
      renderProgress(prior);
      void pollOperation();
      return;
    }
    beginProgress({
      kind: "cutover", target, migrate: true, priorStarted: (prior && prior.started) || null,
      started: null, launched: new Date().toISOString(),
    });
    try {
      await request("/api/storage/cutover", { body: { target, migrate: true, service } });
    } catch (error) {
      if (error.serverMessage) {
        // The host answered: it refused to start the cutover, so nothing runs.
        keep(PENDING_KEY, null);
        cutover = null;
        setBusy(false);
        status("storage-error", error.serverMessage, true);
        return;
      }
      // The connection dropped while the cutover was handed over. It may be
      // running, so observe the record instead of claiming either outcome.
    }
    void pollOperation();
  }

  // --- Progress, recovery and reload -----------------------------------------

  function beginProgress(record) {
    cutover = record;
    progressStart = Date.now();
    keep(PENDING_KEY, record);
    setBusy(true);
    markCardsOffline();
    const upgrade = element("storage-upgrade");
    if (upgrade && upgrade.open) upgrade.close();
    element("storage-progress-reload").hidden = true;
    element("storage-progress-close").hidden = true;
    clear("storage-progress-error");
    renderProgress(null);
    const dialog = element("storage-progress");
    if (!dialog.open) dialog.showModal();
  }

  // The host is being stopped, so no core can answer: the cards read offline and
  // stay that way until the reload the backend's confirmation triggers.
  function markCardsOffline() {
    for (const card of document.querySelectorAll("#agent-list .agent-card")) {
      card.classList.add("is-disabled");
      const main = card.querySelector(".agent-card-main");
      if (main) main.disabled = true;
      const led = card.querySelector(".agent-card-led");
      if (led) {
        led.className = "agent-card-led offline";
        led.setAttribute("aria-label", "Unavailable");
      }
    }
  }

  function matchOperation(operation) {
    if (!cutover) return null;
    if (!operation || operation.operation !== "cutover" || operation.target !== cutover.target) return null;
    if (cutover.started) return operation.started === cutover.started ? operation : null;
    if (operation.started === cutover.priorStarted) return null;
    if (operation.updated && cutover.launched && operation.updated < cutover.launched) return null;
    return operation;
  }

  function renderProgress(operation) {
    const steps = Array.isArray(operation && operation.steps) ? operation.steps : [];
    const done = (name) => steps.some((entry) => entry && entry.name === name && entry.state === "done");
    // Transfer, verification and activation are one catalog transaction and
    // complete together; a legacy mind's `migrate` step belongs to that group.
    const placed = done("relocate") && (!(cutover && cutover.migrate) || done("migrate"));
    const reached = {
      validate: Boolean(operation), stop: done("stop"), transfer: placed, verify: placed,
      activate: placed, restart: done("start") && operation.state === "done", reconnect: false,
    };
    const active = PROGRESS_PHASES.findIndex(([name]) => !reached[name]);
    element("storage-progress-steps").replaceChildren(...PROGRESS_PHASES.map(([name, label], index) => {
      const item = document.createElement("li");
      item.dataset.phase = name;
      item.className = reached[name] ? "is-done" : index === active ? "is-active" : "";
      item.textContent = label;
      return item;
    }));
    if (active < 0) status("storage-progress-summary", "Waiting for the backend to confirm the new location…");
    else status("storage-progress-summary", `${PROGRESS_PHASES[active][1]}… (${active + 1} of ${PROGRESS_PHASES.length})`);
  }

  function restartHint(operation) {
    const argv = operation && operation.restart && operation.restart.argv;
    return Array.isArray(argv) ? ` Restart with: ${argv.join(" ")}` : "";
  }

  async function pollOperation() {
    if (!cutover) return;
    let operation = null;
    try {
      operation = matchOperation(await request("/api/storage/operation"));
    } catch {
      // The host is stopped or restarting: keep observing.
      operation = null;
    }
    if (operation) {
      cutover.started = operation.started;
      cutover.last = operation;
      keep(PENDING_KEY, cutover);
      renderProgress(operation);
      if (operation.state === "failed") return failProgress(operation);
      if (operation.state === "done") return void finishProgress();
    }
    if (Date.now() - progressStart > PROGRESS_LIMIT) {
      status("storage-progress-error",
        "The backend has not reported a finished relocation. Check the host, then reload the page.", true);
      element("storage-progress-reload").hidden = false;
      element("storage-progress-close").hidden = false;
      return;
    }
    progressTimer = setTimeout(() => void pollOperation(), 1500);
  }

  function failProgress(operation) {
    renderProgress(operation);
    element("storage-progress-reload").hidden = false;
    element("storage-progress-close").hidden = false;
    status("storage-progress-error",
      `${operation.error || "The relocation failed."}${restartHint(operation)}`, true);
    keep(PENDING_KEY, null);
  }

  // Success is only ever the backend's word: poll until GET /api/storage answers
  // with the requested root, then reload into the relocated installation.
  async function finishProgress() {
    renderProgress(cutover.last || null);
    // The last phase is the interface's own, and it stays unfinished until the
    // restarted host answers with the new location: the dialog says what it is
    // actually waiting for instead of announcing a reload that may not come.
    status("storage-progress-summary", "Waiting for the backend to confirm the new location…");
    let settled = false;
    for (let attempt = 0; attempt < 200 && !settled; attempt += 1) {
      try {
        const data = await request("/api/storage");
        settled = Boolean(data.roots && data.roots.mycelium === cutover.target);
      } catch {
        // Still restarting.
      }
      if (!settled) await new Promise((resolve) => setTimeout(resolve, 1500));
    }
    if (!settled) {
      status("storage-progress-error",
        "The backend is answering but has not reported the new location. Reload to check again.", true);
      element("storage-progress-reload").hidden = false;
      element("storage-progress-close").hidden = false;
      return;
    }
    const step = element("storage-progress-steps").querySelector('[data-phase="reconnect"]');
    if (step) step.className = "is-done";
    status("storage-progress-summary", "Reloading…");
    keep(PENDING_KEY, null);
    window.location.reload();
  }

  // A stored record, or a cutover the host still reports as running, is resumed
  // by polling: the operation is never submitted a second time.
  async function recoverOperation() {
    let record = read(PENDING_KEY, null);
    if (record && (record.kind !== "cutover"
        || Date.now() - Date.parse(record.launched) > RESUME_WINDOW)) record = null;
    let operation = null;
    try {
      operation = await request("/api/storage/operation");
    } catch {
      operation = null;
    }
    if (!record && operation && operation.state === "running" && operation.operation === "cutover") {
      record = { kind: "cutover", target: operation.target, migrate: null,
                 priorStarted: operation.started, started: operation.started,
                 launched: operation.started || new Date().toISOString() };
    }
    if (!record) {
      if (operation && operation.state === "failed" && operation.error) {
        status("storage-error", `${operation.error}${restartHint(operation)}`, true);
      }
      return false;
    }
    beginProgress(record);
    if (operation && matchOperation(operation)) {
      cutover.started = operation.started;
      cutover.last = operation;
      renderProgress(operation);
      if (operation.state === "failed") failProgress(operation);
      else if (operation.state === "done") void finishProgress();
      else void pollOperation();
      return true;
    }
    void pollOperation();
    return true;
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
    // The archive inventory and the recovery digest are reference detail, not
    // everyday policy: one disclosure below the status lines.
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Archives";
    details.append(summary);
    let disclosed = false;
    for (const archive of mind.archives || []) {
      const state = archive.available ? "Digest checked" : "Unavailable or digest mismatch";
      details.append(line(`${stamp(archive.created)} · ${archive.kind} · ${state} · ${archive.path}`));
      disclosed = true;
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
      details.append(digest);
      disclosed = true;
      actions.append(picker);
    }
    if (disclosed) item.append(details);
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

  // --- Automatic snapshots ---------------------------------------------------

  function renderAutosave(data) {
    const policy = data.policy || {};
    const schedule = data.schedule || null;
    const checkbox = element("autosave-enabled");
    if (document.activeElement !== checkbox) checkbox.checked = Boolean(policy.enabled);
    fill("autosave-interval", policy.intervalHours);
    fill("autosave-count", policy.retentionCount);
    fill("autosave-age", policy.retentionAgeHours);
    fill("autosave-bytes", policy.retentionBytes);
    const notes = [policy.enabled
      ? `Snapshots run every ${policy.intervalHours} h and are pruned beyond the newest ${policy.retentionCount}, older than ${policy.retentionAgeHours} h${policy.retentionBytes ? `, or a total above ${amount(policy.retentionBytes)}` : ""}. Quicksaves and named checkpoints keep their own slots regardless.`
      : "Automatic snapshots are off. Quicksaves and named checkpoints keep their own slots regardless."];
    if (schedule?.state === "running") notes.push("A sweep is running.");
    else if (policy.enabled && schedule?.nextDue) notes.push(`Next sweep: ${stamp(schedule.nextDue)}.`);
    if (schedule?.lastError) notes.push(`Last error: ${schedule.lastError}`);
    status("autosave-policy", notes.join(" "), Boolean(schedule?.lastError));
    element("autosave-now").disabled = readOnly || !policy.enabled;
  }

  async function loadAutosave() {
    try {
      renderAutosave(await request("/api/storage/autosave"));
    } catch (error) {
      status("autosave-policy", error.message, true);
    }
  }

  async function saveAutosavePolicy() {
    clear("autosave-error");
    try {
      const body = { enabled: element("autosave-enabled").checked };
      const interval = Number.parseInt(element("autosave-interval").value, 10);
      const count = Number.parseInt(element("autosave-count").value, 10);
      const age = Number.parseInt(element("autosave-age").value, 10);
      if (Number.isFinite(interval)) body.intervalHours = interval;
      if (Number.isFinite(count)) body.retentionCount = count;
      if (Number.isFinite(age)) body.retentionAgeHours = age;
      const cap = element("autosave-bytes").value.trim();
      if (cap) {
        const bytes = Number.parseInt(cap, 10);
        if (Number.isFinite(bytes)) body.retentionBytes = bytes;
      } else {
        body.retentionBytes = null;
      }
      await request("/api/storage/autosave", { body });
      status("autosave-status", "Autosave policy saved.");
      await loadAutosave();
    } catch (error) {
      clear("autosave-status");
      status("autosave-error", error.message, true);
    }
  }

  async function runAutosaves(button) {
    button.disabled = true;
    clear("autosave-error");
    status("autosave-status", "Running automatic snapshots…");
    try {
      await request("/api/storage/autosave", { body: { action: "run" } });
      status("autosave-status", "Autosave sweep finished.");
      await loadAutosave();
    } catch (error) {
      clear("autosave-status");
      status("autosave-error", error.message, true);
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
    refreshRuntimeDelete();
  }

  // The server re-derives an item's lifecycle itself, so the panel only offers
  // the ones it already marks deletable; the button follows the selection.
  function refreshRuntimeDelete() {
    const boxes = Array.from(element("runtime-items").querySelectorAll("input[type=checkbox]"))
      .filter((box) => box.checked && !box.disabled);
    const button = element("runtime-delete");
    button.disabled = boxes.length === 0;
    button.textContent = boxes.length
      ? `Clean up ${boxes.length} ${boxes.length === 1 ? "item" : "items"}`
      : "Clean up inactive items";
    return boxes.map((box) => box.value);
  }

  async function cleanupRuntime(button) {
    const ids = refreshRuntimeDelete();
    if (!ids.length) return;
    const plural = ids.length === 1 ? "item" : "items";
    if (!window.confirm(`Delete ${ids.length} inactive runtime ${plural}? This cannot be undone.`)) return;
    button.disabled = true;
    clear("runtime-error");
    try {
      const result = await request("/api/storage/runtime", { method: "DELETE", body: { ids, confirm: true } });
      const removed = (result && result.removed) || [];
      await loadRuntime();
      status("runtime-summary",
        `Removed ${removed.length} inactive ${removed.length === 1 ? "item" : "items"}.`);
    } catch (error) {
      status("runtime-error", error.message, true);
    } finally {
      refreshRuntimeDelete();
    }
  }

  function runtimeRow(item) {
    const entry = row();
    const label = document.createElement("label");
    label.className = "storage-check";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.value = item.id;
    box.disabled = !item.deletable;
    box.addEventListener("change", refreshRuntimeDelete);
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
      service = data.service || null;
      backupRoot = (data.backups && data.backups.policy && data.backups.policy.root) || "";
      for (const id of ["storage-root-form", "backup-policy-form", "autosave-form", "storage-manage-minds"]) {
        element(id).hidden = readOnly || (setup && id === "storage-manage-minds");
      }
      renderRoots(data);
      renderMinds(data.minds || []);
      renderBackups(data.backups || {}, data.schedule || null);
      void loadAutosave();
      refreshMigrate();
      clear("storage-error");
      if (element("backup-error").dataset.load) clear("backup-error");
      delete element("backup-error").dataset.load;
    } catch (error) {
      if (revision !== current) return;
      for (const id of ["storage-minds", "backup-minds"]) element(id).replaceChildren();
      for (const id of ["storage-roots", "storage-summary", "backup-policy", "storage-journal",
                        "storage-location-status", "storage-root-status"]) clear(id);
      for (const id of ["storage-root-form", "backup-policy-form", "autosave-form", "storage-manage-minds"]) element(id).hidden = true;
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
    window.selectSettingsCategory?.("storage");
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
  element("storage-root-check").addEventListener("click", () => void checkLocation());
  element("storage-root-path").addEventListener("input", () => refreshMigrate());
  element("storage-root-browse").addEventListener("click", () => openBrowse());
  element("storage-migrate").addEventListener("click", () => openMigrate());
  element("storage-browse-up").addEventListener("click", () => void loadBrowse(browseParent || ""));
  element("storage-browse-home").addEventListener("click", () => void loadBrowse(""));
  element("storage-browse-choose").addEventListener("click", () => chooseBrowsed());
  element("storage-browse-cancel").addEventListener("click", () => browseDialog.close());
  element("storage-migrate-move").addEventListener("click", () => void moveMycelium());
  element("storage-migrate-backup").addEventListener("click", () => void createBackup());
  element("storage-migrate-connect").addEventListener("click", () => void connectExisting());
  element("storage-migrate-cancel").addEventListener("click", () => element("storage-migrate-dialog").close());
  element("storage-progress-close").addEventListener("click", () => element("storage-progress").close());
  element("storage-progress-reload").addEventListener("click", () => window.location.reload());
  element("storage-root-form").addEventListener("submit", (event) => {
    event.preventDefault();
    void checkLocation();
  });
  element("storage-manage-minds").addEventListener("click", () => element("mind-brand").click());
  element("storage-reload").addEventListener("click", () => void loadStorage());
  element("backup-policy-form").addEventListener("submit", (event) => {
    event.preventDefault();
    void savePolicy();
  });
  element("backup-now").addEventListener("click", (event) => void backupAll(event.currentTarget));
  element("autosave-form").addEventListener("submit", (event) => {
    event.preventDefault();
    void saveAutosavePolicy();
  });
  element("autosave-now").addEventListener("click", (event) => void runAutosaves(event.currentTarget));

  element("runtime-reload").addEventListener("click", () => void loadRuntime());
  element("runtime-delete").addEventListener("click", (event) => void cleanupRuntime(event.currentTarget));
  document.addEventListener("mode-change", () => {
    if (!element("settings-view").hidden) void (selected === "runtime" ? loadRuntime() : loadStorage());
  });
  document.addEventListener("mycelium-change", () => {
    if (!element("settings-view").hidden) void (selected === "runtime" ? loadRuntime() : loadStorage());
  });
  window.addEventListener("focus", () => {
    void recoverOperation();
    if (!element("settings-view").hidden) void (selected === "runtime" ? loadRuntime() : loadStorage());
  });
  // A reload, or a reconnection after the host restarted, resumes the recorded
  // cutover instead of submitting a second one.
  void recoverOperation();
})();

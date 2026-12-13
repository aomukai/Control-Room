"use strict";

(() => {
  const field = name => element(`dreaming-${name}`);
  const flags = ["enabled", "structural", "associative", "semantic"];
  const values = ["mode", "time", "idleMinutes", "maxMinutes", "cardId"];
  let snapshot, busy = false, dirty = false;

  function update() {
    const schedule = field("mode").value;
    field("time").disabled = !schedule.includes("daily");
    field("idleMinutes").disabled = !schedule.includes("idle");
    const card = field("cardId").value;
    field("semantic").disabled = !card || !snapshot?.cards.some(c => c.id === card);
    if (field("semantic").disabled) field("semantic").checked = false;
    field("fields").disabled = busy || !snapshot;
    field("save").disabled = busy || !dirty || !snapshot;
    field("reload").disabled = busy;
    field("run").disabled = busy || dirty || !snapshot || ["running", "queued"].includes(snapshot.status.state);
  }

  function settings() {
    const result = {};
    for (const key of flags) result[key] = field(key).checked;
    for (const key of values) {
      const input = field(key);
      result[key] = input.disabled ? snapshot.settings[key] : input.value;
    }
    result.idleMinutes = Number(result.idleMinutes);
    result.maxMinutes = Number(result.maxMinutes);
    return result;
  }

  async function sync(action = "load") {
    if (busy) return;
    const run = action === "run";
    const options = action === "load" ? {} : { body: run ? {} : settings() };
    busy = true;
    update();
    show("dreaming-error");
    try {
      const data = await request(run ? "/api/dreaming/run" : "/api/dreaming", options);
      const { cards, settings: saved, status } = data;
      field("cardId").replaceChildren(new Option("No core selected", ""),
        ...cards.map(card => new Option(card.name, card.id)));
      for (const key of values) field(key).value = saved[key];
      for (const key of flags) field(key).checked = saved[key];
      snapshot = data;
      dirty = false;
      if (saved.semantic && (!saved.cardId || !cards.some(c => c.id === saved.cardId))) {
        field("cardId").value = "";
        dirty = true;
        show("dreaming-error", "The saved semantic core is unavailable. Choose an eligible core or save with semantic planning off.");
      }
      show("dreaming-status", [action === "save" && "Saved.", status.state, status.detail,
        `Last run: ${status.lastRun || "never"}`].filter(Boolean).join(" · "));
    } catch (error) {
      show("dreaming-error", error.message);
    } finally {
      busy = false;
      update();
    }
  }

  field("form").addEventListener("input", event => {
    if (event.target === field("cardId")) field("semantic").checked = false;
    dirty = true;
    update();
    show("dreaming-status", "Unsaved changes. Save before running.");
  });
  field("form").addEventListener("submit", event => {
    event.preventDefault();
    if (!field("save").disabled) return sync("save");
  });
  field("run").addEventListener("click", () => sync("run"));
  field("reload").addEventListener("click", () => {
    if (!dirty || window.confirm("Discard unsaved Dreaming settings?")) return sync();
  });
  function refresh() {
    if (mode === "settings-view" && !dirty) return sync();
  }
  document.addEventListener("mode-change", refresh);
  document.addEventListener("core-settings-catalog-change", refresh);
  window.setInterval(() => {
    if (!document.hidden && ["running", "queued"].includes(snapshot?.status.state)) refresh();
  }, 8000);
  refresh();
})();

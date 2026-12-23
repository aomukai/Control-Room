"use strict";

// Settings categories: the Settings surface is a two-column layout with one
// visible category at a time. This module owns the selection, keeps it in
// localStorage so a reload reopens the same category, and announces the choice
// with a "settings-category-change" event. It never dispatches "mode-change";
// the mode is app.js's. The Memory surface reads window.settingsCategory() to
// know whether the Memories panel is on screen.
(() => {
  const KEY = "control-room.settings-category.v1";
  const CATEGORIES = ["general", "cores", "providers", "mycelium", "storage", "runtimes", "widgets"];
  const buttons = Array.from(document.querySelectorAll(".settings-nav-item[data-settings-category]"));
  const sections = Array.from(document.querySelectorAll(".settings-section[data-settings-category]"));
  const main = document.querySelector(".settings-main");
  let current = null;

  function remembered() {
    try {
      const name = localStorage.getItem(KEY);
      return CATEGORIES.includes(name) ? name : "general";
    } catch {
      return "general";
    }
  }

  function remember(name) {
    try { localStorage.setItem(KEY, name); } catch { /* optional */ }
  }

  // Paint the nav and reveal one section, no announcement: the stored choice is
  // not a change, so nothing may fire before the modules that listen are loaded.
  function render(name) {
    current = name;
    for (const button of buttons) {
      const on = button.dataset.settingsCategory === name;
      button.classList.toggle("active", on);
      button.setAttribute("aria-current", String(on));
      button.setAttribute("aria-pressed", String(on));
    }
    for (const section of sections) {
      const on = section.dataset.settingsCategory === name;
      section.classList.toggle("active", on);
      section.hidden = !on;
    }
  }

  function selectSettingsCategory(name, { focus = false, persist = true } = {}) {
    if (!CATEGORIES.includes(name)) return false;
    if (persist) remember(name);
    const changed = name !== current;
    render(name);
    if (changed && main) main.scrollTop = 0;
    if (focus) buttons.find((button) => button.dataset.settingsCategory === name)?.focus();
    if (changed) document.dispatchEvent(new CustomEvent("settings-category-change", { detail: { name } }));
    return true;
  }

  function nextCategory(from, key) {
    if (key === "Home") return CATEGORIES[0];
    if (key === "End") return CATEGORIES[CATEGORIES.length - 1];
    const step = key === "ArrowUp" || key === "ArrowLeft" ? -1 : 1;
    return CATEGORIES[(CATEGORIES.indexOf(from) + step + CATEGORIES.length) % CATEGORIES.length];
  }

  for (const button of buttons) {
    button.addEventListener("click", () => selectSettingsCategory(button.dataset.settingsCategory));
    button.addEventListener("keydown", (event) => {
      if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      selectSettingsCategory(nextCategory(button.dataset.settingsCategory, event.key), { focus: true });
    });
  }

  window.selectSettingsCategory = selectSettingsCategory;
  window.settingsCategory = () => current;

  // Open on the remembered category, and reopen it whenever Settings is entered.
  render(remembered());
  document.addEventListener("mode-change", () => {
    if (mode === "settings-view") window.selectSettingsCategory(remembered(), { persist: false });
  });
})();

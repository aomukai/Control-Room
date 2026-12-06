"use strict";

// Appearance settings: persisted text-size scale applied through --font-scale.
(() => {
  const KEY = "control-room.appearance";
  const MIN = 85;
  const MAX = 140;

  const slider = document.getElementById("appearance-font-scale");
  const output = document.getElementById("appearance-font-scale-value");
  if (!slider || !output) return;

  function read() {
    try {
      const scale = Number(JSON.parse(localStorage.getItem(KEY) || "{}").fontScale);
      return Number.isFinite(scale) ? Math.min(MAX, Math.max(MIN, scale)) : 100;
    } catch {
      return 100;
    }
  }

  let percent = read();

  function apply() {
    document.documentElement.style.setProperty("--font-scale", String(percent / 100));
    slider.value = String(percent);
    output.textContent = `${percent}%`;
  }

  slider.addEventListener("input", () => {
    percent = Math.min(MAX, Math.max(MIN, Number(slider.value) || 100));
    apply();
  });
  slider.addEventListener("change", () => {
    try {
      localStorage.setItem(KEY, JSON.stringify({ fontScale: percent }));
    } catch {
      // Keep the choice for this page only.
    }
  });

  apply();
})();

"use strict";

// The memory-access notice is informational, never a gate: callers fire
// window.showMemoryNotice(route) and continue. The host is consulted in the
// background and the notice appears only when a lookup would leave this
// computer and the card has not been muted.

(() => {
  const notice = element("memory-access-notice");
  const muteRow = element("memory-access-mute-row");

  // Last /check payload per route key, plus the route that owns whatever the
  // notice element currently shows.
  const states = new Map();
  let visibleKey = null;
  let visibleRoute = null;
  let generation = 0;

  function key(route) {
    if (!route) return null;
    return route.presetId ? `card:${route.presetId}` : JSON.stringify([route.runtimeId, route.provider]);
  }

  function hide() {
    notice.hidden = true;
    visibleKey = null;
    visibleRoute = null;
  }

  function paint(route, routeKey, status) {
    visibleKey = routeKey;
    visibleRoute = route;
    element("memory-access-provider").textContent = status.label || "—";
    element("memory-access-model").textContent = status.model || "—";
    element("memory-access-endpoint").textContent = status.endpoint || "—";
    element("memory-access-leaves").textContent = status.local
      ? "Stay on this computer." : "Leave this computer.";
    element("memory-access-mute").checked = false;
    muteRow.hidden = !route.presetId;
    notice.hidden = false;
  }

  window.showMemoryNotice = async (route) => {
    const routeKey = key(route);
    if (!routeKey) return hide();
    const epoch = ++generation;
    let status;
    try {
      status = await request("/api/memory-access/check", { body: route });
    } catch {
      if (epoch === generation) hide();
      return;
    }
    if (!status) return;
    states.set(routeKey, status);
    if (epoch !== generation) return;
    if (status.local || status.muted) return hide();
    paint(route, routeKey, status);
  };

  // Synchronous view of the last fetched state for a route. Returns null until a
  // check has completed; otherwise an object with:
  //   applies     whether that route would surface the notice right now
  //   local/muted booleans from the host response
  //   label/endpoint/model/destination display-only fields
  //   showing     whether that route currently owns the visible notice
  window.memoryNoticeFor = (route) => {
    const routeKey = key(route);
    const status = states.get(routeKey);
    if (!status) return null;
    return {
      applies: !status.local && !status.muted,
      local: Boolean(status.local),
      muted: Boolean(status.muted),
      label: status.label ?? null,
      endpoint: status.endpoint ?? null,
      model: status.model ?? null,
      destination: status.destination ?? null,
      showing: visibleKey === routeKey && !notice.hidden,
    };
  };

  window.muteMemoryNotice = async (route) => {
    if (!route?.presetId) return;
    const routeKey = key(route);
    await request("/api/memory-access/mute", { body: { presetId: route.presetId } });
    const status = states.get(routeKey);
    if (status) status.muted = true;
    if (visibleKey === routeKey) hide();
  };

  element("memory-access-dismiss").addEventListener("click", hide);
  element("memory-access-mute").addEventListener("change", ({ target }) => {
    if (target.checked && visibleRoute) window.muteMemoryNotice(visibleRoute);
  });
})();

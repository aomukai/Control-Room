"use strict";

(() => {
  const dialog = element("memory-access-dialog");
  const remember = element("memory-access-remember");
  const grants = new Map();
  let current;
  let account;
  let generation = 0;

  function key(route) {
    if (!route) return null;
    return route.presetId ? `card:${route.presetId}` : JSON.stringify([route.runtimeId, route.provider]);
  }

  async function release(grant) {
    if (!grant) return;
    try {
      await request("/api/memory-access/release", { body: { grant } });
    } catch {
      // The browser has discarded the token even if the host is unavailable.
    }
  }

  function releaseKey(routeKey) {
    const cached = grants.get(routeKey);
    grants.delete(routeKey);
    return release(cached?.grant);
  }

  window.memoryGrantFor = (route) => grants.get(key(route))?.grant;

  window.revalidateMemoryDestinationGrants = async () => {
    await Promise.all([...grants.entries()].map(async ([routeKey, cached]) => {
      try {
        const status = await request("/api/memory-access/check", { body: cached.route });
        if (grants.get(routeKey) === cached && status.destination !== cached.destination) await releaseKey(routeKey);
      } catch {
        if (grants.get(routeKey) === cached) await releaseKey(routeKey);
      }
    }));
  };

  window.activateMemoryDestination = (route) => {
    const next = key(route);
    if (current === next) return;
    const previous = current;
    current = next;
    releaseKey(previous);
  };

  function prompt(label, card) {
    if (dialog.open) return Promise.resolve(null);
    show("memory-access-description", `Memory lookup results leave your computer and go to ${label}.`);
    element("memory-access-remember-row").hidden = !card;
    remember.checked = false;
    dialog.returnValue = "";
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => {
        const decision = dialog.returnValue;
        resolve({ decision: decision === "allow" ? "allow" : "deny", remember: Boolean(card && decision && remember.checked) });
      }, { once: true });
      dialog.showModal();
    });
  }

  window.authorizeMemoryDestination = async (route, isCurrent = () => true) => {
    const routeKey = key(route);
    const epoch = generation;
    const stillCurrent = () => generation === epoch && isCurrent();
    const status = await request("/api/memory-access/check", { body: route });
    if (!stillCurrent()) return { accepted: false };
    const cached = grants.get(routeKey);
    if (cached) {
      if (status.decision !== "deny" && status.destination === cached.destination) return { accepted: true };
      releaseKey(routeKey);
    }
    if (status.local || status.decision === "allow") return { accepted: true };
    if (status.decision === "deny") return { accepted: false, remembered: true };

    const choice = await prompt(status.label || "the selected provider", Boolean(route.presetId));
    if (!choice || !stillCurrent()) return { accepted: false };
    const result = await request("/api/memory-access/choose", {
      body: { ...route, destination: status.destination, ...choice },
    });
    if (!stillCurrent()) {
      release(result.grant);
      return { accepted: false };
    }
    if (choice.decision !== "allow") return { accepted: false };
    if (result.grant) grants.set(routeKey, { route, grant: result.grant, destination: status.destination });
    return { accepted: true };
  };

  window.releaseCardMemoryGrant = (presetId) => releaseKey(key({ presetId }));

  window.forgetCardMemoryChoice = async (presetId) => {
    await request("/api/memory-access/forget", { body: { presetId } });
    await releaseKey(key({ presetId }));
  };

  function syncDestination() {
    queueMicrotask(() => {
      const route = window.memorySurfaceActive?.() ? null
        : mode === "chat-workbench" && workbenchAgent === "direct" ? window.directMemoryDestination?.()
          : window.nativeMemoryDestination?.();
      window.activateMemoryDestination(route);
    });
  }

  document.addEventListener("mode-change", syncDestination);
  document.addEventListener("storage-panel-change", syncDestination);
  document.addEventListener("workbench-agent-change", syncDestination);
  document.addEventListener("core-preset-ready", syncDestination);
  document.addEventListener("memory-route-change", syncDestination);
  window.addEventListener("pagehide", () => {
    for (const { grant } of grants.values()) {
      fetch("/api/memory-access/release", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ grant }), keepalive: true,
      }).catch(() => {});
    }
    grants.clear();
  });
  document.addEventListener("chatgpt-auth-change", ({ detail }) => {
    const next = detail.state === "connected" && detail.planUsage ? detail.account?.id : null;
    if (next === account) return;
    const initial = account === undefined;
    account = next;
    if (initial) return;
    ++generation;
    if (dialog.open) dialog.close("");
    for (const routeKey of grants.keys()) releaseKey(routeKey);
  });
})();

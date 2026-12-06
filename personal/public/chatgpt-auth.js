"use strict";

(() => {
  const status = element("chatgpt-account-status");
  const signIn = element("chatgpt-sign-in");
  const add = element("chatgpt-add-account");
  const enable = element("chatgpt-enable-plan");
  const disconnect = element("chatgpt-disconnect");
  const accountSelect = element("chatgpt-account-select");
  const authorize = element("chatgpt-authorize");
  const manage = element("chatgpt-manage");
  let info;
  let busy = false;
  let timer;
  let update = 0;

  function trustedUrl(value, hostnames) {
    try {
      const url = new URL(value);
      return url.protocol === "https:" && !url.username && !url.password && hostnames.includes(url.hostname)
        ? url.href : null;
    } catch {
      return null;
    }
  }

  function render() {
    const connected = info?.state === "connected";
    const connecting = info?.state === "connecting";
    const previous = accountSelect.value;
    const rows = Array.isArray(info?.accounts) ? info.accounts : [];
    accountSelect.replaceChildren(...rows.map((account, index) => {
      const option = document.createElement("option");
      option.value = account.id;
      option.textContent = account.email || account.name || `Account ${index + 1}`;
      return option;
    }));
    const active = rows.find(({ id }) => id === info?.account?.id);
    accountSelect.value = rows.some(({ id }) => id === previous) ? previous : active?.id || rows[0]?.id || "";
    element("chatgpt-saved-accounts").hidden = rows.length < 2;
    accountSelect.disabled = busy || connecting;
    const account = info?.account?.email || info?.account?.name;
    status.textContent = connecting ? "Waiting for ChatGPT sign-in…"
      : connected ? `${account || "Connected"}${info.planUsage ? " · ChatGPT plan enabled" : ""}`
        : info ? "Disconnected" : "Connection status unavailable";
    signIn.disabled = busy || connecting;
    signIn.hidden = connected && (!rows.length || accountSelect.value === active?.id);
    add.hidden = !rows.length;
    add.disabled = busy || connecting;
    enable.hidden = !connected || Boolean(info.planUsage);
    enable.disabled = busy || connecting;
    disconnect.hidden = !connected && !connecting;
    disconnect.disabled = busy;
    authorize.hidden = !connecting || !authorize.hasAttribute("href");
    const usageUrl = trustedUrl(info?.manageUrl, ["chatgpt.com"]);
    manage.hidden = !connected || !usageUrl;
    if (usageUrl) manage.href = usageUrl;
    else manage.removeAttribute("href");
  }

  function applyStatus(next) {
    const changed = !info || info.state !== next.state || info.planUsage !== next.planUsage
      || info.account?.id !== next.account?.id || info.account?.email !== next.account?.email;
    info = next;
    show("chatgpt-account-error", info?.error || "");
    render();
    if (changed) document.dispatchEvent(new CustomEvent("chatgpt-auth-change", { detail: info }));
  }

  async function read() {
    const version = ++update;
    clearTimeout(timer);
    try {
      const next = await request("/api/chatgpt-auth/status");
      if (version === update) applyStatus(next);
    } catch (error) {
      if (version === update) {
        show("chatgpt-account-error", error.message);
        render();
      }
    } finally {
      if (version === update && info?.state === "connecting") timer = setTimeout(read, 1250);
    }
  }

  async function connect(body) {
    if (busy) return;
    ++update;
    clearTimeout(timer);
    let page = window.open("about:blank", "_blank");
    if (page) page.opener = null;
    authorize.removeAttribute("href");
    busy = true;
    render();
    show("chatgpt-account-error");
    try {
      const result = await request("/api/chatgpt-auth/start", { body });
      if (result.authorizeUrl) {
        const url = trustedUrl(result.authorizeUrl, ["auth.openai.com", "chatgpt.com"]);
        if (!url) throw new Error("ChatGPT returned an invalid sign-in URL.");
        authorize.href = url;
        if (page && !page.closed) page.location.replace(url);
      } else {
        page?.close();
      }
      applyStatus(result);
      await read();
    } catch (error) {
      page?.close();
      show("chatgpt-account-error", error.message);
    } finally {
      busy = false;
      render();
    }
  }

  signIn.addEventListener("click", () => connect(accountSelect.value ? { accountId: accountSelect.value } : {}));
  add.addEventListener("click", () => connect({ add: true }));
  enable.addEventListener("click", () => connect({ reconsent: true }));
  accountSelect.addEventListener("change", render);
  disconnect.addEventListener("click", async () => {
    if (busy) return;
    ++update;
    clearTimeout(timer);
    busy = true;
    render();
    show("chatgpt-account-error");
    try {
      await request("/api/chatgpt-auth/disconnect", { body: {} });
      authorize.removeAttribute("href");
      await read();
    } catch (error) {
      show("chatgpt-account-error", error.message);
    } finally {
      busy = false;
      render();
    }
  });
  read();
})();

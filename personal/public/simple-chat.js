"use strict";

// Shared by the personal dashboard and the standard floating card chat.
// These cards cannot use the IDE/agent "native" chat (it routes a turn through a
// CLI runtime), so they talk to the plain simple-chat route instead, which keeps
// saved conversations per (mind, card) server-side. CLI-only cards keep using the
// native path in this same panel — see openCardChat() in app.js, which chooses
// between the two: `cardIsSimpleChat(preset)` decides.
//
// This module owns the #simple-chat-view DOM. It is deliberately independent of
// native.js: it renders and persists its own turns and never touches approvals,
// auto-approve or the agent event stream.
(() => {
  const active = { card: null, cardId: null, turns: [], sending: false, controller: null, remember: false };
  let attachments = null;
  let generation = 0;
  let selection = null;
  let savedConversations = [];
  let loading = false;
  let switching = false;
  const embedded = () => window.personalDashboard?.isPersonal();
  window.setChatSwitching = (value) => {
    switching = value;
    setBusy(active.sending);
  };

  const view = () => element("simple-chat-view");
  const base = () => (activeView ? `${activeView.base}/simple-chat` : null);

  function attachmentsCtl() {
    if (!attachments) {
      attachments = window.Attachments.create({
        form: element("simple-chat-form"),
        textarea: element("simple-chat-question"),
        chips: element("simple-chat-chips"),
        picker: element("simple-chat-attach"),
        input: element("simple-chat-files"),
      });
    }
    return attachments;
  }

  // Warn before sending when this card's model is set to text only: the attached
  // image is sent as a note rather than as pixels, so it is never silently dropped.
  function renderAttachmentWarning() {
    const warning = active.card?.vision === false && attachmentsCtl().items.some((item) => item.kind === "image")
      ? "This model is set to text only, so the attached image is described as a note, not sent as pixels. Set image support under Settings → OpenAI-compatible providers."
      : "";
    show("simple-chat-attachment-warning", warning);
    element("simple-chat-attachment-warning").hidden = !warning;
  }

  new MutationObserver(renderAttachmentWarning).observe(element("simple-chat-chips"), { childList: true });

  function setBusy(busy) {
    active.sending = busy;
    const blocked = busy || loading || switching;
    if (embedded()) element("core-select-conversation").disabled = blocked;
    element("simple-chat-saved").disabled = blocked || !savedConversations.length;
    element("simple-chat-send").disabled = blocked || !active.card;
    element("simple-chat-stop").disabled = !active.controller;
    element("simple-chat-question").readOnly = blocked || !active.card;
    element("simple-chat-new").disabled = blocked;
    element("simple-chat-conversations").disabled = blocked || !savedConversations.length;
  }

  // Session-scoped "Remember" control on the chat panel. It is a ONE-WAY latch:
  // before it is on it reads as an off switch the user can flip on (one action);
  // once ON it stays ON for this session and locks (non-interactive). It governs
  // whether THIS conversation's exchanges are written to memory; it never
  // changes the card's stored Ask/On/Off choice, and it resets on New conversation.
  function setRemember(on) {
    active.remember = Boolean(on);
    if (!active.sending) setStatus("Ready", "ready");
    const button = element("simple-chat-remember");
    if (!button) return;
    button.classList.toggle("is-on", active.remember);
    button.classList.toggle("is-off", !active.remember);
    button.setAttribute("aria-pressed", active.remember ? "true" : "false");
    // Locked once ON: the latch cannot be flipped back off mid-session.
    button.disabled = active.remember;
    button.textContent = active.remember ? "\uD83D\uDD12 Remember: On" : "Remember: Off";
    button.title = active.remember
      ? "Mycelium native: each message starts fresh, with memory recall instead of chat history. Locked on for this session."
      : "Using conventional chat history. Turn on to use Mycelium for future exchanges.";
  }

  function showCounts({ toolCalls, memoryLookups }) {
    element("simple-chat-tools").textContent = toolCalls;
    element("simple-chat-memories").textContent = memoryLookups;
  }

  function resetStrip() {
    showCounts({ toolCalls: 0, memoryLookups: 0 });
    element("simple-chat-elapsed").textContent = "0s";
  }

  function setStatus(text, state) {
    const bar = element("simple-chat-statusbar");
    const label = element("simple-chat-status");
    if (label) label.textContent = text === "Ready" && active.remember ? "Ready · Mycelium native" : text;
    if (bar) bar.dataset.state = state || "ready";
  }

  function disclosure(label, list) {
    const panel = document.createElement("details");
    panel.className = "chat-web";
    const summary = document.createElement("summary");
    summary.textContent = `${label} (${list.childElementCount})`;
    panel.append(summary, list);
    return panel;
  }

  function renderSources(sources) {
    if (!Array.isArray(sources)) return null;
    const list = document.createElement("ol");
    for (const source of sources) {
      if (typeof source?.url !== "string") continue;
      let url;
      try { url = new URL(source.url); } catch { continue; }
      if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) continue;
      const item = document.createElement("li");
      const link = document.createElement("a");
      link.href = url.href;
      link.title = url.href;
      link.textContent = source.title || url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      const kind = source.opened === true ? (source.truncated ? "Opened · excerpt" : "Opened")
        : source.opened === false ? "Search result only" : "";
      item.append(link, ` · ${url.host}${kind ? ` · ${kind}` : ""}`);
      list.append(item);
    }
    return list.childElementCount ? disclosure("Sources", list) : null;
  }

  const actions = { search: "Searching", fetch: "Fetching", check: "Checking" };
  const results = { running: "In progress", ok: "Done", empty: "No results", failed: "Failed" };

  function renderActivity(events) {
    if (!Array.isArray(events) || !events.length) return null;
    const list = document.createElement("ul");
    for (const event of events) {
      const item = document.createElement("li");
      const count = Number.isInteger(event.count) ? ` (${event.count})` : "";
      item.textContent = `${actions[event.kind]}: ${event.label} — ${results[event.status]}${count}`;
      list.append(item);
    }
    return disclosure("Web activity", list);
  }

  function watchActivity(requestId, token, signal) {
    const box = element("simple-chat-history");
    resetStrip();
    const started = performance.now();
    function tick() {
      if (token === generation) element("simple-chat-elapsed").textContent = formatNativeElapsed(performance.now() - started);
    }
    const clock = setInterval(tick, 1000);
    signal.addEventListener("abort", () => {
      clearInterval(clock);
      tick();
    }, { once: true });
    let panel, previous, timer;
    async function poll() {
      if (signal.aborted || token !== generation) return;
      try {
        const { events, waitingForMemory, activityStats } = await request(`/api/simple-chat/activity/${requestId}`, { signal });
        if (signal.aborted || token !== generation) return;
        if (activityStats) showCounts(activityStats);
        const running = events?.findLast(event => event.status === "running");
        setStatus(waitingForMemory ? "Waiting for Mycelium to save the last exchange…"
          : activityStats?.recalling ? "Looking up Mycelium…"
          : running ? `${actions[running.kind]}…` : "Thinking...", "busy");
        const snapshot = JSON.stringify(events);
        if (events?.length && snapshot !== previous) {
          const pinned = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
          const next = renderActivity(events);
          if (panel) {
            panel.querySelector("summary").textContent = next.querySelector("summary").textContent;
            panel.lastElementChild.replaceWith(next.lastElementChild);
          } else {
            panel = next;
            panel.open = true;
            box.append(panel);
          }
          if (pinned) box.scrollTop = box.scrollHeight;
          previous = snapshot;
        }
      } catch { /* Activity is optional; registration can race the first GET. */ }
      if (!signal.aborted && token === generation) timer = setTimeout(poll, 750);
    }
    timer = setTimeout(poll, 300);
    signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
  }

  function renderBlock(title, text, className, created, sources, webActivity) {
    const container = document.createElement("div");
    container.className = className;
    const heading = document.createElement("h3");
    heading.textContent = title;
    if (created) {
      const when = new Date(created);
      if (!Number.isNaN(when.getTime())) {
        const stamp = document.createElement("time");
        stamp.className = "chat-time";
        stamp.dateTime = when.toISOString();
        stamp.title = when.toLocaleString();
        stamp.textContent = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        heading.after(stamp);
      }
    }
    const content = document.createElement("div");
    content.className = "memory-text markdown-body";
    if (window.Markdown) window.Markdown.renderInto(content, text);
    else content.textContent = text;
    container.append(heading, content);
    const activity = renderActivity(webActivity);
    if (activity) container.append(activity);
    const sourcesNode = renderSources(sources);
    if (sourcesNode) container.append(sourcesNode);
    return container;
  }

  function renderTranscript() {
    const box = element("simple-chat-history");
    box.replaceChildren();
    const label = active.card?.name || "Assistant";
    for (const turn of active.turns) {
      const isUser = turn.role === "user";
      box.append(renderBlock(isUser ? "You" : label, turn.text,
        isUser ? "chat-message user" : "chat-message assistant", turn.created, turn.sources, turn.webActivity));
    }
    box.scrollTop = box.scrollHeight;
  }

  function populateConversations() {
    const sel = element("simple-chat-conversations");
    function option(id, text) {
      const item = document.createElement("option");
      item.value = id;
      item.textContent = text;
      return item;
    }
    sel.replaceChildren(option("", savedConversations.length ? "New conversation" : "No saved conversations"),
      ...savedConversations.map(({ id, title }) => option(id, title)));
    sel.value = selection || "";
    element("simple-chat-saved").disabled = active.sending || loading || switching || !savedConversations.length;
  }

  async function loadHistory(card, conversationId = null) {
    const token = ++generation;
    resetStrip();
    const url = `${base()}/${encodeURIComponent(card.id)}?conversationId=${encodeURIComponent(conversationId || "")}`;
    loading = true;
    setBusy(false);
    try {
      const data = await request(url);
      if (token !== generation) return;
      if (!Array.isArray(data.conversations) || !Array.isArray(data.turns)) {
        throw new Error("This server does not support Workbench history yet.");
      }
      selection = data.conversationId || null;
      savedConversations = data.conversations;
      active.turns = data.turns;
      renderTranscript();
      show("simple-chat-error", selection === "recovered"
        ? "Recovered chat history from before this conversation was saved. Sending a message starts a new conversation with fresh context." : "");
    } catch (error) {
      if (token === generation) show("simple-chat-error", error.message);
    } finally {
      if (token === generation) {
        loading = false;
        populateConversations();
        setBusy(false);
      }
    }
  }

  // --- per-card memory consent ----------------------------------------------
  // When a card's chats feed the IDE memory pipeline through a destination that
  // requires consent, offer a small inline prompt the first time so the user
  // doesn't have to detour through Memory settings. The choice is remembered
  // per card server-side. The prompt is inline above the transcript and never
  // blocks sending a message.
  function consentBox() {
    const panel = document.querySelector(".simple-chat-panel");
    if (!panel) return null;
    let box = element("simple-chat-consent");
    if (!box) {
      box = document.createElement("div");
      box.id = "simple-chat-consent";
      box.className = "simple-chat-consent";
      box.hidden = true;
      panel.prepend(box);
    }
    return box;
  }

  function hideConsent() {
    const box = consentBox();
    if (box) {
      box.hidden = true;
      box.replaceChildren();
    }
  }

  async function postConsent(decision, remember) {
    const card = active.card;
    const box = consentBox();
    if (!card || !base()) return;
    if (box) box.hidden = true;
    try {
      await request(`${base()}/${encodeURIComponent(card.id)}/memory-consent`, {
        body: { decision, remember: Boolean(remember) },
      });
    } catch (error) {
      show("simple-chat-error", error.message);
    }
  }

  function showConsentPrompt() {
    const box = consentBox();
    if (!box) return;
    box.replaceChildren();
    const question = document.createElement("p");
    question.className = "simple-chat-consent-question";
    question.textContent = "Let me remember our chats from this card? You can keep messaging either way.";
    const actions = document.createElement("div");
    actions.className = "simple-chat-consent-actions";
    const remember = document.createElement("label");
    remember.className = "simple-chat-consent-remember";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = true;
    const label = document.createElement("span");
    label.textContent = "Remember this choice";
    remember.append(checkbox, label);
    const allow = document.createElement("button");
    allow.type = "button";
    allow.className = "primary";
    allow.textContent = "Remember this";
    allow.addEventListener("click", () => { setRemember(true); postConsent("allow", checkbox.checked); });
    const deny = document.createElement("button");
    deny.type = "button";
    deny.textContent = "Don't";
    deny.addEventListener("click", () => { setRemember(false); postConsent("deny", checkbox.checked); });
    actions.append(allow, deny);
    box.append(question, remember, actions);
    box.hidden = false;
  }

  async function loadConsentState() {
    const card = active.card;
    const token = generation;
    hideConsent();
    setRemember(false);
    if (!card || !base()) return;
    let state;
    try {
      state = await request(`${base()}/${encodeURIComponent(card.id)}/memory-consent`);
    } catch (error) {
      return; // Consent is best-effort; never block the chat on it.
    }
    if (token !== generation) return;
    // Session default: remember ON only if this card is already consented.
    if (!active.remember) setRemember(Boolean(state && state.enabled && (state.approved || !state.requiresConsent)));
    if (!state || !state.enabled || !state.requiresConsent || state.approved) return;
    if (state.choice === "deny") return;
    if (state.choice === "allow" && state.choiceKey && state.choiceKey === state.key) {
      // The card already trusts this exact destination — grant silently.
      await postConsent("allow", true);
      if (token === generation) setRemember(true);
      return;
    }
    showConsentPrompt();
  }

  window.openSimpleChat = async (card) => {
    const scopeUrl = base();
    const keepDraft = embedded() && active.scopeUrl === scopeUrl;
    if (embedded() && active.cardId !== card?.id) setRemember(false);
    if (active.cardId === card?.id && active.scopeUrl === scopeUrl && active.sending) {
      view().hidden = false;
      if (!embedded()) element("native-view").hidden = true;
      return;
    }
    ++generation;
    resetStrip();
    active.scopeUrl = scopeUrl;
    active.controller = null;
    loading = false;
    selection = null;
    savedConversations = [];
    active.card = card;
    active.cardId = card?.id || null;
    active.turns = [];
    element("simple-chat-heading").textContent = "Chat";
    const scope = element("simple-chat-scope");
    scope.textContent = card?.name || "Chat";
    scope.title = card?.name || "";
    show("simple-chat-error");
    setStatus("Ready", "ready");
    if (!keepDraft) element("simple-chat-question").value = "";
    view().hidden = false;
    const chat = element("native-view");
    if (chat && !embedded()) chat.hidden = true;
    if (!keepDraft) attachmentsCtl().clear();
    renderAttachmentWarning();
    setBusy(false);
    renderTranscript();
    populateConversations();
    hideConsent();
    if (!card || !base()) return;
    const history = loadHistory(card);
    const token = generation;
    loadConsentState();
    await history;
    if (token === generation && (!embedded() || mode === "chat-workbench")) element("simple-chat-question").focus();
  };

  // Hide the view without touching the saved conversation (click-outside/resume).
  window.closeSimpleChat = () => {
    if (view()) view().hidden = true;
  };

  element("simple-chat-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const card = active.card;
    if (!card || active.sending || loading || switching || !base()) return;
    const token = generation;
    const question = element("simple-chat-question").value;
    if (!question.trim() && !attachmentsCtl().items.length) {
      show("simple-chat-error", "Enter a message.");
      element("simple-chat-question").focus();
      return;
    }
    show("simple-chat-error");
    // Show the user's own message immediately, before the reply arrives.
    const optimistic = { role: "user", text: question, created: new Date().toISOString() };
    active.turns.push(optimistic);
    renderTranscript();
    element("simple-chat-question").value = "";
    setBusy(true);
    // Reading an attached file counts as "thinking" too.
    if (attachmentsCtl().items.length) setStatus("Thinking...", "busy");
    const resolved = attachmentsCtl().items.length
      ? await attachmentsCtl().resolveFiles()
      : { files: [], error: "" };
    if (token !== generation) return;
    if (resolved.error) {
      active.turns = active.turns.filter((t) => t !== optimistic);
      renderTranscript();
      element("simple-chat-question").value = question;
      show("simple-chat-error", resolved.error);
      setBusy(false);
      setStatus("Ready", "ready");
      return;
    }
    // Search is governed by the card's own "internet" setting, set in the card
    // editor, so there is no per-message toggle here.
    const controller = new AbortController();
    active.controller = controller;
    setBusy(true);
    setStatus("Thinking...", "busy");
    try {
      const requestId = crypto.randomUUID();
      watchActivity(requestId, token, controller.signal);
      // A recovered transcript is a client-side view the server cannot append to;
      // continue in a fresh conversation with fresh context.
      const conversationId = selection === "recovered" ? null : selection;
      const data = await request(base(), {
        body: { presetId: card.id, requestId, conversationId,
          ...(embedded() && card.registry && card.digest
            ? { coreRegistry: card.registry, coreDigest: card.digest } : {}),
          question: question.trim() ? question : "Please see the attached files.", files: resolved.files,
          remember: active.remember },
        signal: controller.signal,
      });
      if (token !== generation) return;
      if (data.activityStats) showCounts(data.activityStats);
      selection = data.conversationId;
      const notices = [
        data.memoryWarning ? "Reply saved to chat, but Mycelium capture failed. The next turn may lack context." : "",
        data.attachmentNotice || "",
      ].filter(Boolean);
      show("simple-chat-error", notices.join(" "));
      active.turns = data.turns;
      const first = active.turns.find(({ role }) => role === "user");
      const description = savedConversations.find(({ id }) => id === selection)?.title;
      savedConversations = [{ id: selection, title: description || first?.text.trim().slice(0, 80) || "Saved conversation" },
        ...savedConversations.filter(({ id }) => id !== selection)];
      renderTranscript();
      populateConversations();
      element("simple-chat-question").value = "";
      attachmentsCtl().clear();
    } catch (err) {
      if (token === generation) {
        active.turns = active.turns.filter((t) => t !== optimistic);
        renderTranscript();
        element("simple-chat-question").value = question;
        if (err.name !== "AbortError") show("simple-chat-error", err.message);
      }
    } finally {
      controller.abort(); // Stop activity polling, including any outstanding GET.
      if (token === generation) {
        active.controller = null;
        setBusy(false);
        setStatus("Ready", "ready");
        element("simple-chat-question").focus();
      }
    }
  });

  element("simple-chat-stop").addEventListener("click", () => {
    if (active.controller) active.controller.abort();
  });

  function startNewConversation() {
    if (!active.card || active.sending || loading) return;
    ++generation;
    resetStrip();
    selection = null;
    active.turns = [];
    renderTranscript();
    populateConversations();
    show("simple-chat-error");
    setStatus("Ready", "ready");
    setBusy(false);
    loadConsentState();
    element("simple-chat-question").focus();
  }

  element("simple-chat-new").addEventListener("click", startNewConversation);

  // Session Remember latch: one action flips it ON; once ON it locks and can no
  // longer be turned off for this session. Never touches the card's stored choice.
  element("simple-chat-remember").addEventListener("click", () => {
    if (active.remember) return; // already latched ON and locked
    setRemember(true);
  });

  element("simple-chat-saved").addEventListener("click", () => {
    const picker = element("simple-chat-picker");
    const select = element("simple-chat-conversations");
    element("simple-chat-options").replaceChildren(...savedConversations.map(({ id, title }) => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = title || "Saved conversation";
      button.setAttribute("aria-current", String(id === selection));
      button.addEventListener("click", () => {
        picker.close();
        select.value = id;
        select.dispatchEvent(new Event("change"));
      });
      return button;
    }));
    picker.showModal();
  });

  element("simple-chat-conversations").addEventListener("change", async (event) => {
    if (!active.card || active.sending || loading) return;
    if (!event.target.value) { startNewConversation(); return; }
    const task = loadHistory(active.card, event.target.value);
    loadConsentState();
    await task;
  });

  element("simple-chat-question").addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !element("simple-chat-send").disabled) {
      event.preventDefault();
      element("simple-chat-form").requestSubmit();
    }
  });

  // A different mind while a chat is open reloads against the same card.
  document.addEventListener("mycelium-change", () => {
    if (active.card && view() && !view().hidden) window.openSimpleChat(active.card);
  });
})();

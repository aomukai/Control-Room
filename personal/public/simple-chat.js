"use strict";

// Floating workbench card chat for cards that name an OpenAI-compatible endpoint.
// These cards cannot use the IDE/agent "native" chat (it routes a turn through a
// CLI runtime), so they talk to the plain simple-chat route instead, which keeps
// one conversation per (mind, card) server-side. CLI-only cards keep using the
// native path in this same panel — see openCardChat() in app.js, which chooses
// between the two: `cardIsSimpleChat(preset)` decides.
//
// This module owns the #simple-chat-view DOM. It is deliberately independent of
// native.js: it renders and persists its own turns and never touches approvals,
// auto-approve or the agent event stream.
(() => {
  const active = { card: null, cardId: null, turns: [], sending: false, controller: null };
  let attachments = null;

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

  function setBusy(busy) {
    active.sending = busy;
    element("simple-chat-send").disabled = busy || !active.card;
    element("simple-chat-stop").disabled = !busy;
    element("simple-chat-question").readOnly = busy;
  }

  // One simple status at a time in the slim bar above the composer:
  // "Searching..." (web search/fetch), "Thinking..." (model call or reading an
  // attachment) or "Ready" (idle). `state` drives the dot colour/animation.
  function setStatus(text, state) {
    const bar = element("simple-chat-statusbar");
    const label = element("simple-chat-status");
    if (label) label.textContent = text;
    if (bar) bar.dataset.state = state || "ready";
  }

  function renderSources(sources) {
    if (!Array.isArray(sources) || !sources.length) return null;
    const list = document.createElement("ul");
    list.className = "chat-sources";
    const label = document.createElement("li");
    label.className = "chat-sources-label";
    label.textContent = "Sources";
    list.append(label);
    for (const source of sources) {
      const item = document.createElement("li");
      const link = document.createElement("a");
      link.href = source.url;
      link.textContent = source.title || source.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      item.append(link);
      list.append(item);
    }
    return list;
  }

  function renderBlock(title, text, className, created, sources) {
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
        isUser ? "chat-message user" : "chat-message assistant", turn.created, turn.sources));
    }
    box.scrollTop = box.scrollHeight;
  }

  // The panel keeps a single saved conversation per card, so the "history"
  // dropdown reflects that one conversation (and the first question as its name).
  function populateConversations() {
    const sel = element("simple-chat-conversations");
    const first = active.turns.find((turn) => turn.role === "user");
    const option = document.createElement("option");
    if (active.turns.length) {
      option.value = active.cardId || "current";
      option.textContent = (first?.text || "Saved conversation").slice(0, 80);
    } else {
      option.value = "";
      option.textContent = "No saved conversation";
    }
    sel.replaceChildren(option);
    sel.value = option.value;
  }

  window.openSimpleChat = async (card) => {
    active.card = card;
    active.cardId = card?.id || null;
    active.turns = [];
    element("simple-chat-heading").textContent = "Chat";
    const scope = element("simple-chat-scope");
    scope.textContent = card?.name || "Chat";
    scope.title = card?.name || "";
    show("simple-chat-error");
    setStatus("Ready", "ready");
    element("simple-chat-question").value = "";
    view().hidden = false;
    const chat = element("native-view");
    if (chat) chat.hidden = true;
    attachmentsCtl().clear();
    setBusy(false);
    renderTranscript();
    populateConversations();
    if (!card || !base()) return;
    try {
      const data = await request(`${base()}/${encodeURIComponent(card.id)}`);
      if (active.cardId !== card.id) return;
      active.turns = Array.isArray(data.turns) ? data.turns : [];
      renderTranscript();
      populateConversations();
    } catch (error) {
      if (active.cardId === card.id) show("simple-chat-error", error.message);
    }
    element("simple-chat-question").focus();
  };

  // Hide the view without touching the saved conversation (click-outside/resume).
  window.closeSimpleChat = () => {
    if (view()) view().hidden = true;
  };

  element("simple-chat-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const card = active.card;
    if (!card || active.sending || !base()) return;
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
    // Reading an attached file counts as "thinking" too.
    if (attachmentsCtl().items.length) setStatus("Thinking...", "busy");
    const resolved = attachmentsCtl().items.length
      ? await attachmentsCtl().resolveFiles()
      : { files: [], error: "" };
    if (resolved.error) {
      active.turns = active.turns.filter((t) => t !== optimistic);
      renderTranscript();
      element("simple-chat-question").value = question;
      show("simple-chat-error", resolved.error);
      if (active.cardId === card.id) setStatus("Ready", "ready");
      return;
    }
    // Search is governed by the card's own "internet" setting, set in the card
    // editor, so there is no per-message toggle here.
    const controller = new AbortController();
    active.controller = controller;
    setBusy(true);
    setStatus(card.internet === false ? "Thinking..." : "Searching...", "busy");
    try {
      const data = await request(base(), {
        body: { presetId: card.id, question, files: resolved.files },
        signal: controller.signal,
      });
      if (active.cardId !== card.id) return;
      active.turns = Array.isArray(data.turns) ? data.turns : active.turns;
      renderTranscript();
      populateConversations();
      element("simple-chat-question").value = "";
      attachmentsCtl().clear();
    } catch (err) {
      if (err.name === "AbortError") return;
      if (active.cardId === card.id) {
        active.turns = active.turns.filter((t) => t !== optimistic);
        renderTranscript();
        element("simple-chat-question").value = question;
        show("simple-chat-error", err.message);
      }
    } finally {
      if (active.cardId === card.id) {
        setBusy(false);
        setStatus("Ready", "ready");
        element("simple-chat-question").focus();
      }
    }
  });

  element("simple-chat-stop").addEventListener("click", () => {
    if (active.controller) active.controller.abort();
  });

  element("simple-chat-new").addEventListener("click", async () => {
    const card = active.card;
    if (!card || !base()) return;
    try {
      await request(`${base()}/${encodeURIComponent(card.id)}`, { method: "DELETE" });
      if (active.cardId !== card.id) return;
      active.turns = [];
      renderTranscript();
      populateConversations();
      show("simple-chat-error");
      setStatus("Ready", "ready");
    } catch (error) {
      show("simple-chat-error", error.message);
    }
  });

  element("simple-chat-conversations").addEventListener("change", async () => {
    const card = active.card;
    if (!card || !base()) return;
    try {
      const data = await request(`${base()}/${encodeURIComponent(card.id)}`);
      if (active.cardId !== card.id) return;
      active.turns = Array.isArray(data.turns) ? data.turns : [];
      renderTranscript();
    } catch (error) {
      show("simple-chat-error", error.message);
    }
  });

  element("simple-chat-question").addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !element("simple-chat-send").disabled) {
      event.preventDefault();
      element("simple-chat-form").requestSubmit();
    }
  });

  // A different mind while a card chat is open reloads against the same card.
  document.addEventListener("mycelium-change", () => {
    if (active.card && view() && !view().hidden) window.openSimpleChat(active.card);
  });
})();
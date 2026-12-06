"use strict";

(() => {
  const chatSelect = element("personal-chat-select");
  const coreSelect = element("personal-chat-core");
  const message = element("personal-chat-message");
  const send = element("personal-chat-send");
  const retry = element("personal-chat-retry");
  const turns = element("personal-chat-turns");
  const startNew = element("personal-chat-new");
  const refresh = element("personal-chat-refresh");
  const scopes = new Map();
  let current;
  let modelSelection = 0;
  let confirmingSend = false;

  const attachments = window.Attachments.create({
    form: element("personal-chat-form"),
    textarea: message,
    chips: element("personal-chat-chips"),
    picker: element("personal-chat-attach"),
    input: element("personal-chat-files"),
  });

  function chatElement(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function markdownElement(text) {
    const node = document.createElement("div");
    node.className = "memory-text markdown-body";
    if (window.Markdown) window.Markdown.renderInto(node, text || "");
    else node.textContent = text || "";
    return node;
  }

  function option(id, label) {
    const node = chatElement("option", label);
    node.value = id;
    return node;
  }

  function selectionKey(view) {
    return `control-room.conversation.${view.id}`;
  }

  function rememberSelection(view) {
    try {
      sessionStorage.setItem(selectionKey(view), view.state.selected);
    } catch {
      // Keep the selection in the current page.
    }
  }

  function clearPoll(view) {
    clearTimeout(view?.timer);
  }

  function chatUrl(view, id, action = "") {
    return `${view.base}/${encodeURIComponent(id)}${action}`;
  }

  function draft(view, id = view.state.selected) {
    if (!view.state.drafts.has(id)) view.state.drafts.set(id, { message: "" });
    return view.state.drafts.get(id);
  }

  function capturesIn(chat) {
    return chat?.turns.flatMap((turn) => turn.receipts) || [];
  }

  function renderChoices(view) {
    const { conversations, cores, selected } = view.state;
    chatSelect.replaceChildren(option("", "Unsaved conversation"),
      ...conversations.map(({ id, title, kind }) => {
        const source = kind === "native" ? "Agent" : kind === "chatgpt-import" ? "ChatGPT" : "";
        return option(id, source ? `${title} (${source})` : title);
      }));
    chatSelect.value = selected;
    coreSelect.replaceChildren(option("", "Choose a model"), ...cores.map(({ id, name, provider }) =>
      option(id, provider === "chatgpt-plan" ? `${name} · Using ChatGPT plan` : name)));
    syncCoreChoice(view);
  }

  function syncCoreChoice(view) {
    const { selected, cores, chats } = view.state;
    const lastCore = chats.get(selected)?.turns.findLast((turn) => turn.core)?.core;
    const preset = window.activeCorePreset?.("direct");
    const preferred = draft(view).core || lastCore || (preset?.model ? `chatgpt-plan:${preset.model}` : "");
    const unavailable = Boolean(preferred && !cores.some(({ id }) => id === preferred));
    coreSelect.options[0].textContent = unavailable ? "Previous model unavailable · Choose a model" : "Choose a model";
    coreSelect.value = unavailable ? "" : preferred || cores[0]?.id || "";
  }

  function renderControls(view) {
    const { state } = view;
    const pending = state.pending.has(state.selected);
    const chat = state.chats.get(state.selected);
    const kind = chat?.kind || state.conversations.find(({ id }) => id === state.selected)?.kind || "direct";
    const lastCore = chat?.turns.findLast((turn) => turn.core)?.core;
    const legacy = kind === "direct" && Boolean(lastCore && !lastCore.startsWith("chatgpt-plan:"));
    const readOnly = kind !== "direct" || legacy;
    const planAvailable = state.cores.length > 0;
    const sending = confirmingSend || pending || Boolean(chat?.turns.some((turn) => turn.state === "running"));
    const captures = capturesIn(chat);
    const waiting = captures.some((entry) => entry.state === "queued");
    const queuedCount = (state.queued || []).filter((item) => item.chatId === state.selected).length;
    chatSelect.disabled = !state.ready;
    startNew.disabled = !state.ready || (!state.selected && pending);
    refresh.disabled = Boolean(view.loading);
    message.disabled = !state.ready;
    message.readOnly = false;
    coreSelect.disabled = !state.ready || sending;
    const notice = kind === "native" ? "Saved agent transcript. Continue the session in Agent chat."
      : kind === "chatgpt-import" ? "Imported ChatGPT transcript."
      : legacy ? "Saved local conversation. Start an Agent chat to use a local CLI."
      : state.ready && !planAvailable ? "ChatGPT plan usage is required to send a message. Check the ChatGPT account settings."
      : "";
    element("personal-chat-form").hidden = readOnly || !planAvailable;
    element("personal-chat-transcript").hidden = !notice;
    show("personal-chat-transcript", notice);
    send.disabled = readOnly || !state.ready || !coreSelect.value || Boolean(view.loading);
    retry.hidden = !captures.some((entry) => entry.state === "failed");
    retry.disabled = Boolean(view.retrying);
    show("personal-chat-status", sending
      ? (queuedCount ? `Queued ${queuedCount} message${queuedCount > 1 ? "s" : ""} — waiting for the current turn…` : "Waiting for an answer…")
      : view.loading ? "Loading conversation…" : waiting ? "Memory capture queued…" : "");
  }

  function renderChat(view) {
    const state = view.state;
    const chat = state.chats.get(state.selected);
    const scope = activeView;
    const scroll = turns.scrollHeight - turns.scrollTop - turns.clientHeight < 24;
    const rows = (chat?.turns || []).map((turn) => {
      const section = chatElement("section", "", "personal-chat-turn");
      const imported = chat.kind === "chatgpt-import" || turn.provenance?.origin === "chatgpt-import";
      const core = imported ? "ChatGPT"
        : turn.core === "codex-native" ? "Codex" : state.cores.find(({ id }) => id === turn.core)?.name || turn.core;
      const question = chatElement("div", "", "personal-chat-prompt");
      question.append(chatElement("h3", imported ? "User" : "You"), markdownElement(turn.question));
      const response = chatElement("div", "", "personal-chat-response");
      if (!imported || turn.answer) {
        response.append(chatElement("h3", (imported ? core : recordedSpeaker(turn.provenance) || core) || "Assistant"));
      }
      if (turn.answer) response.append(markdownElement(turn.answer));
      else if (turn.error) response.append(chatElement("p", turn.error, "error"));
      else if (turn.state === "running") response.append(chatElement("p", "Waiting for an answer…", "status"));
      if (turn.activity) {
        const activity = chatElement("details", "", "memory-inspector");
        activity.append(chatElement("summary", "Agent activity"), chatElement("p", turn.activity, "memory-text"));
        response.append(activity);
      }
      if (turn.evidence.length) {
        const evidence = chatElement("details", "", "memory-inspector");
        evidence.append(chatElement("summary", `Memories consulted (${turn.evidence.length})`));
        for (const id of turn.evidence) evidence.append(memoryInspector(scope, id, { includeText: true }));
        response.append(evidence);
      }

      if (turn.capture) {
        const queued = turn.receipts.some((entry) => entry.state === "queued");
        const failed = turn.receipts.filter((entry) => entry.state === "failed");
        if (failed.length) {
          response.append(chatElement("p", `Memory capture failed. ${failed[0].error || ""}`, "error"));
        } else if (queued) {
          response.append(chatElement("p", "Memory capture queued.", "status"));
        } else if (turn.receipts.length) {
          response.append(chatElement("p", "Saved in this mind’s memory.", "status"));
        }
      }
      const provenance = provenanceDetails(turn.provenance);
      if (provenance) response.append(provenance);
      if (!imported || turn.question) section.append(question);
      if (response.childElementCount) section.append(response);
      return section;
    });
    turns.replaceChildren(...rows);
    if (scroll) turns.scrollTop = turns.scrollHeight;
    renderControls(view);
  }

  function updateChat(view, chat) {
    const previous = view.state.chats.get(chat.id);
    view.state.chats.set(chat.id, chat);
    const saved = view.state.drafts.get(chat.id);
    const received = saved?.attempt && chat.turns.some(({ id, state }) =>
      id === saved.attempt.id && state !== "running");
    if (received) {
      saved.message = "";
      delete saved.attempt;
      delete saved.core;
    }
    if (current !== view || view.state.selected !== chat.id) return;
    if (received) message.value = "";
    syncCoreChoice(view);
    renderChat(view);
    scheduleChatPoll(view);
    const sealed = (record) => capturesIn(record).filter((entry) => entry.state === "sealed").length;
    if (activeView?.id === view.id && sealed(chat) > sealed(previous)) {
      recall(activeView, activeView.appliedQuery);
    }
  }

  function scheduleChatPoll(view) {
    clearPoll(view);
    const id = view.state.selected;
    const chat = view.state.chats.get(id);
    const running = chat?.turns.some((turn) => turn.state === "running");
    const capturing = capturesIn(chat).some((entry) => entry.state === "queued");
    if (running || capturing) view.timer = setTimeout(() => readChat(view, id, { quiet: true }), 850);
    else dispatchQueuedTurn(view);
  }

  function dispatchQueuedTurn(view) {
    if (!view || current !== view) return;
    const id = view.state.selected;
    if (view.state.pending.has(id)) return;
    if (view.state.chats.get(id)?.turns.some((turn) => turn.state === "running")) return;
    const index = (view.state.queued || []).findIndex((item) => item.chatId === id);
    if (index < 0) return;
    const next = view.state.queued.splice(index, 1)[0];
    message.value = next.question;
    draft(view).message = next.question;
    element("personal-chat-form").requestSubmit();
  }

  async function readChat(view, id, { quiet = false } = {}) {
    const load = { id, quiet };
    view.load = load;
    if (!quiet) {
      view.loading = true;
      renderControls(view);
    }
    try {
      const chat = await request(chatUrl(view, id), { signal: view.controller.signal });
      if (current === view && view.load === load) {
        updateChat(view, chat);
        if (!quiet || element("personal-chat-error").textContent === view.pollError) show("personal-chat-error");
        view.pollError = null;
      }
    } catch (error) {
      if (current === view && view.load === load) {
        show("personal-chat-error", error.message);
        if (quiet) {
          view.pollError = error.message;
          scheduleChatPoll(view);
        }
      }
    } finally {
      if (current === view && view.load === load) {
        view.loading = false;
        renderControls(view);
      }
    }
  }

  function chooseChat(view, id) {
    clearPoll(view);
    view.load = null;
    view.loading = false;
    view.state.selected = id;
    rememberSelection(view);
    const saved = draft(view);
    message.value = saved.message;
    chatSelect.value = id;
    syncCoreChoice(view);
    document.dispatchEvent(new CustomEvent("memory-route-change"));
    show("personal-chat-error");
    renderChat(view);
    if (id) readChat(view, id);
  }

  async function loadChoices(view) {
    clearPoll(view);
    view.load = null;
    const catalog = {};
    view.catalog = catalog;
    view.loading = true;
    renderControls(view);
    try {
      const { conversations, cores } = await request(view.base, { signal: view.controller.signal });
      if (current !== view || view.catalog !== catalog) return;
      Object.assign(view.state, {
        conversations, cores: cores.filter(({ provider }) => provider === "chatgpt-plan"), ready: true,
      });
      if (!conversations.some(({ id }) => id === view.state.selected)) view.state.selected = "";
      renderChoices(view);
      chooseChat(view, view.state.selected);
    } catch (error) {
      if (current !== view || view.catalog !== catalog) return;
      view.loading = false;
      show("personal-chat-error", error.message);
      renderControls(view);
    }
  }

  window.setConversationMycelium = (mycelium) => {
    current?.controller.abort();
    clearPoll(current);
    current = null;
    turns.replaceChildren();
    show("personal-chat-error");
    show("personal-chat-status");
    const panel = element("personal-conversations");
    panel.hidden = !mycelium || Boolean(mycelium.readOnly);
    if (panel.hidden) {
      chatSelect.replaceChildren();
      coreSelect.replaceChildren();
      message.value = "";
      show("personal-chat-capture");
      return;
    }

    const state = scopes.get(mycelium.id) || {
      selected: "", conversations: [], cores: [], chats: new Map(), drafts: new Map(), pending: new Map(), queued: [],
    };
    const view = {
      id: mycelium.id,
      identityId: mycelium.identity?.id || null,
      base: `/api/mycelia/${encodeURIComponent(mycelium.id)}/conversations`,
      controller: new AbortController(), state,
    };
    if (!scopes.has(view.id)) {
      try {
        state.selected = sessionStorage.getItem(selectionKey(view)) || "";
      } catch {
        // Start with a fresh conversation when storage is unavailable.
      }
      scopes.set(view.id, state);
    }
    current = view;
    const composerLabel = `Message to ${mycelium.identity?.name || mycelium.name}`;
    show("personal-chat-message-label", composerLabel);
    message.placeholder = composerLabel;
    show("personal-chat-capture", "Completed exchanges are saved to memory.");
    renderChoices(view);
    message.value = draft(view).message;
    renderChat(view);
    loadChoices(view);
  };

  chatSelect.addEventListener("change", () => chooseChat(current, chatSelect.value));
  startNew.addEventListener("click", () => {
    chooseChat(current, "");
    message.focus();
  });
  refresh.addEventListener("click", () => {
    if (!current) return;
    loadChoices(current);
  });
  message.addEventListener("input", () => {
    if (current) draft(current).message = message.value;
  });
  document.addEventListener("chatgpt-auth-change", () => {
    if (current) loadChoices(current);
  });

  message.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !send.disabled) {
      event.preventDefault();
      element("personal-chat-form").requestSubmit();
    }
  });

  document.addEventListener("core-preset-ready", () => {
    if (!current) return;
    syncCoreChoice(current);
    renderControls(current);
  });

  document.addEventListener("core-preset-change", ({ detail }) => {
    if (!current || detail.surface !== "direct") return;
    const preset = detail.preset;
    if (preset?.model) {
      const intended = `chatgpt-plan:${preset.model}`;
      const previous = current.state.chats.get(current.state.selected)?.turns.findLast((turn) => turn.core)?.core;
      if (current.state.selected && previous && previous !== intended) chooseChat(current, "");
      draft(current).core = intended;
    } else {
      delete draft(current).core;
    }
    syncCoreChoice(current);
    renderControls(current);
  });

  function memoryRoute(core, preset = window.activeCorePreset?.("direct")) {
    if (preset?.model && core === `chatgpt-plan:${preset.model}`) return { presetId: preset.id };
    return { runtimeId: "chatgpt-plan", provider: "chatgpt-plan" };
  }

  window.directMemoryDestination = () => coreSelect.value ? memoryRoute(coreSelect.value) : null;

  coreSelect.addEventListener("change", async () => {
    const view = current;
    if (!view) return;
    const selected = view.state.selected;
    const core = coreSelect.value;
    const sequence = ++modelSelection;
    const stillCurrent = () => current === view && view.state.selected === selected && modelSelection === sequence
      && mode === "chat-workbench" && workbenchAgent === "direct";
    syncCoreChoice(view);
    if (!core) return;
    const route = memoryRoute(core, null);
    try {
      const choice = await window.authorizeMemoryDestination(route, stillCurrent);
      if (!stillCurrent() || !choice.accepted) return;
      window.clearCorePreset?.("direct");
      draft(view).core = core;
      window.activateMemoryDestination(route);
      syncCoreChoice(view);
      renderControls(view);
    } catch (error) {
      if (stillCurrent()) show("personal-chat-error", error.message);
    }
  });

  element("personal-chat-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const view = current;
    if (!view || send.disabled) return;
    const { state } = view;
    const originalId = state.selected;
    const question = message.value;
    if (!question.trim() && !attachments.items.length) {
      show("personal-chat-error", "Enter a message.");
      message.focus();
      return;
    }
    const running = state.pending.has(state.selected)
      || Boolean(state.chats.get(state.selected)?.turns.some((turn) => turn.state === "running"));
    if (running) {
      // Queue the message to dispatch automatically when the current turn finishes.
      state.queued.push({ chatId: state.selected, question, core: coreSelect.value });
      message.value = "";
      draft(view).message = "";
      attachments.clear();
      renderControls(view);
      return;
    }
    const { note, error: attachError } = await attachments.resolve(null);
    if (attachError) {
      show("personal-chat-error", attachError);
      return;
    }
    const outgoing = note ? question + note : question;
    if (note) attachments.clear();
    const saved = draft(view);
    const core = coreSelect.value;
    const generation = ++modelSelection;
    const routeVisible = () => current === view && modelSelection === generation && coreSelect.value === core
      && mode === "chat-workbench" && workbenchAgent === "direct";
    const stillCurrent = () => routeVisible() && state.selected === originalId;
    const route = memoryRoute(core);
    confirmingSend = true;
    renderControls(view);
    try {
      const choice = await window.authorizeMemoryDestination(route, stillCurrent);
      if (!stillCurrent() || !choice.accepted) {
        if (stillCurrent() && choice.remembered) {
          show("personal-chat-error", "Memory lookups were canceled for this card. Reset its choice in Manage core cards to change it.");
        }
        return;
      }
      window.activateMemoryDestination(route);
    } catch (error) {
      if (stillCurrent()) show("personal-chat-error", error.message);
      return;
    } finally {
      confirmingSend = false;
      if (current) renderControls(current);
    }
    const preset = window.activeCorePreset?.("direct");
    const presetId = preset?.model && core === `chatgpt-plan:${preset.model}` ? preset.id : undefined;
    const signature = JSON.stringify([question, core, view.identityId, presetId]);
    const id = saved.attempt?.signature === signature ? saved.attempt.id : crypto.randomUUID().replaceAll("-", "");
    saved.attempt = { signature, id };
    let chatId = originalId;
    const operation = { id };
    state.pending.set(chatId, operation);
    clearPoll(view);
    view.load = null;
    renderControls(view);
    show("personal-chat-error");
    try {
      if (!chatId) {
        const title = [...(question.trim() || "Attachment").replace(/\s+/g, " ")].slice(0, 45).join("");
        const created = await request(view.base, { body: { title } });
        chatId = created.id;
        state.conversations.unshift(created);
        state.drafts.set(chatId, saved);
        state.drafts.delete(originalId);
        state.pending.delete(originalId);
        state.pending.set(chatId, operation);
        if (state.selected === originalId) {
          state.selected = chatId;
          rememberSelection(view);
        }
        if (current?.state === state) renderChoices(current);
      }
      if (!routeVisible()) return;
      const chat = await request(chatUrl(view, chatId, "/turns"), {
        body: {
          id, question: outgoing, core, capture: true, identityId: view.identityId, presetId,
          memoryGrant: window.memoryGrantFor(route),
        },
      });
      const visibleView = current?.state === state && state.selected === chatId ? current : null;
      if (visibleView?.load?.id === chatId) {
        visibleView.load = null;
        visibleView.loading = false;
      }
      updateChat(visibleView || view, chat);
    } catch (error) {
      if (current?.state === state && (state.selected === chatId || state.selected === originalId)) {
        show("personal-chat-error", error.message);
      }
    } finally {
      state.pending.delete(chatId);
      if (current?.state === state) {
        renderControls(current);
        scheduleChatPoll(current);
      }
    }
  });

  retry.addEventListener("click", async () => {
    const view = current;
    const id = view?.state.selected;
    if (!id || view.retrying) return;
    view.retrying = true;
    renderControls(view);
    show("personal-chat-error");
    try {
      const chat = await request(chatUrl(view, id, "/retry"), { body: {} });
      updateChat(view, chat);
    } catch (error) {
      if (current === view && view.state.selected === id) show("personal-chat-error", error.message);
    } finally {
      view.retrying = false;
      if (current === view) renderControls(view);
    }
  });
})();

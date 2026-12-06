"use strict";

(() => {
  const panel = element("chatgpt-import");
  const details = document.createElement("details");
  details.innerHTML = `
    <summary>Import a ChatGPT conversation</summary>
    <label>Conversation JSON from your ChatGPT data export
      <input type="file" accept=".json,application/json">
    </label>
    <label hidden>Conversation to import<select></select></label>
    <button type="button" hidden></button>
    <p role="status" class="status"></p>`;
  panel.append(details);
  const file = details.querySelector("input");
  const choices = details.querySelector("select");
  const confirm = details.querySelector("button");
  const status = details.querySelector("[role=status]");
  let catalog = [];
  let revision = 0;

  function clear() {
    revision++;
    catalog = [];
    choices.replaceChildren();
    choices.disabled = false;
    choices.parentElement.hidden = true;
    confirm.hidden = true;
    status.textContent = "";
  }

  document.addEventListener("mycelium-change", () => {
    clear();
    details.open = false;
    file.value = "";
  });

  file.addEventListener("change", async () => {
    clear();
    const selected = file.files[0];
    if (!selected) return;
    const attempt = revision;
    try {
      const json = JSON.parse(await selected.text());
      if (revision !== attempt) return;
      catalog = (Array.isArray(json) ? json : [json]).filter(chat =>
        chat && typeof chat.mapping === "object" && chat.mapping && chat.current_node &&
        (chat.id || chat.conversation_id));
      if (!catalog.length) throw new Error("Choose the extracted conversations JSON file from a ChatGPT export.");
      choices.add(new Option("Choose a conversation", ""));
      catalog.forEach((chat, index) => choices.add(new Option(chat.title || "Untitled conversation", String(index))));
      choices.parentElement.hidden = false;
      confirm.hidden = false;
      confirm.disabled = true;
      confirm.textContent = `Import into ${element("scope-title").textContent}`;
    } catch (error) {
      if (attempt === revision) status.textContent = error instanceof SyntaxError ? "Choose an extracted JSON file." : error.message;
    }
  });
  choices.addEventListener("change", () => { confirm.disabled = choices.value === ""; });

  function visibleMessages(chat) {
    const seen = new Set();
    const messages = [];
    let key = chat.current_node;
    while (key != null) {
      if (seen.has(key) || !Object.hasOwn(chat.mapping, key)) throw new Error("The exported conversation branch is incomplete.");
      seen.add(key);
      const { message, parent } = chat.mapping[key];
      key = parent;
      const role = message?.author?.role;
      if (!["user", "assistant"].includes(role) || message.metadata?.is_visually_hidden_from_conversation ||
          (message.recipient && message.recipient !== "all") ||
          (message.channel && message.channel !== "final") ||
          !["text", "multimodal_text"].includes(message.content?.content_type)) continue;
      const text = message.content.parts?.filter(part => typeof part === "string").join("\n");
      if (text?.trim()) messages.push({ role, text, time: message.create_time ?? null });
    }
    return messages.reverse();
  }

  confirm.addEventListener("click", async () => {
    const view = activeView;
    if (!view || view.readOnly || choices.value === "") return;
    const attempt = revision;
    const chat = catalog[Number(choices.value)];
    confirm.disabled = true;
    choices.disabled = true;
    try {
      const messages = visibleMessages(chat);
      if (!messages.length) throw new Error("This conversation has no visible text messages.");
      const body = { externalId: chat.conversation_id || chat.id, title: chat.title || "Untitled conversation", messages };
      if (new Blob([JSON.stringify(body)]).size > 2 * 1024 * 1024) throw new Error("This conversation exceeds the 2 MiB import limit.");
      const result = await request(`${view.base}/chatgpt-import`, { body });
      if (activeView !== view || revision !== attempt) return;
      status.textContent = result.added ? `Imported ${result.added} messages into ${element("scope-title").textContent}.` : "This conversation is already up to date.";
      element("personal-chat-refresh").click();
    } catch (error) {
      if (activeView === view && revision === attempt) status.textContent = error.message;
    } finally {
      if (revision === attempt) {
        confirm.disabled = choices.value === "";
        choices.disabled = false;
      }
    }
  });
})();

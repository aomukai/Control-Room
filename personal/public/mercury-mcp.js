"use strict";
(() => {
  const labels = {
    recall: "Recall personal memories",
    remember: "Save new memories",
    activity: "Read personal tasks, pending decisions and recent native replies",
    history: "Search and read personal chat history",
    skills: "List and read skills",
    tasks: "Dispatch, inspect, steer and cancel Control Room work",
    chat: "Ask Mercury directly (can use tools, delegate work and save memories)"
  };
  window.mercuryMCP = function mount(parent, request) {
    const panel = document.createElement("section");
    panel.id = "mercury-mcp";
    panel.className = "scope-panel";
    panel.innerHTML = `
      <h3>Mercury MCP server</h3>
      <p class="status">Connect a trusted local harness over stdio. These permissions apply to all Mercury MCP clients on this OS account. Your harness may send results to its model provider.</p>
      <fieldset disabled><legend>Tool permissions</legend></fieldset>
      <div class="actions"><button type="button" disabled>Save permissions</button>
        <button type="button" disabled>Disable all</button></div>
      <p role="status" class="status"></p>
      <label>Client configuration<select>
        <option>OpenCode</option><option>Claude Code / JSON</option><option>Codex / TOML</option><option>Command and arguments</option>
      </select></label>
      <textarea readonly rows="9" aria-label="Mercury MCP configuration" spellcheck="false"></textarea>
      <button type="button" disabled>Copy configuration</button>
      <p class="status">Merge this entry into your client settings and reconnect. In a fresh session ask “Use Mercury to recall what we last worked on.” Unchecking every permission disables tool access.</p>`;
    parent.append(panel);
    const [save, disable, copy] = panel.querySelectorAll("button");
    const fields = panel.querySelector("fieldset");
    const output = panel.querySelector("textarea");
    const select = panel.querySelector("select");
    const note = panel.querySelector("[role=status]");
    let loaded = false;
    function render(data) {
      if (!data || loaded) return;
      loaded = true;
      for (const [value,text] of Object.entries(labels)) {
        const label = document.createElement("label");
        label.className = "actions";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = value;
        input.checked = data.permissions.includes(value);
        label.append(input,text);
        fields.append(label);
      }
      const {command,args} = data;
      select.onchange = () => {
        const formats = [
          {mcp:{mercury:{type:"local",command:[command,...args],enabled:true}}},
          {mcpServers:{mercury:{command,args}}},
          "[mcp_servers.mercury]\ncommand = "+JSON.stringify(command)+"\nargs = "+JSON.stringify(args),
          {command,args}
        ];
        const selected = formats[select.selectedIndex];
        output.value = typeof selected === "string" ? selected : JSON.stringify(selected,null,2);
      };
      select.onchange();
      fields.disabled = save.disabled = disable.disabled = copy.disabled = false;
    }
    async function apply(permissions) {
      save.disabled = disable.disabled = fields.disabled = true;
      try {
        const result = await request({action:"mcp_configure",settings:{permissions}});
        for (const input of fields.querySelectorAll("input")) input.checked = result.permissions.includes(input.value);
        note.textContent = result.permissions.length ? "Saved. Reconnect clients to refresh their tool lists." : "MCP tools disabled.";
      } catch (e) { note.textContent = "Changes were not confirmed. " + e.message; }
      finally { save.disabled = disable.disabled = fields.disabled = false; }
    }
    save.onclick = () => apply(Array.from(fields.querySelectorAll(":checked"), el=>el.value));
    disable.onclick = () => apply([]);
    copy.onclick = async () => {
      try { await navigator.clipboard.writeText(output.value); note.textContent = "Copied."; }
      catch { output.select(); note.textContent = "Press Ctrl+C to copy."; }
    };
    return render;
  };
})();

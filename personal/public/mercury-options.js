"use strict";
(() => {
  const names = { discord:"Discord", telegram:"Telegram", slack:"Slack", matrix:"Matrix", mattermost:"Mattermost" };
  const guides = {
    discord: [
      'Sign in to the <a href="https://discord.com/developers/applications">Discord Developer Portal</a>. Choose New Application, give it a name and open Bot. Create the bot if prompted.',
      'Under Bot → Privileged Gateway Intents enable Message Content Intent. Enable Server Members Intent if using roles. Save Changes. Reset Token, copy it once and paste it below. Resetting an existing token revokes it.',
      'Under Installation enable Guild Install. Select Discord Provided Link, scopes bot and applications.commands, and permissions View Channels, Send Messages, Read Message History and Send Messages in Threads. Save and open the install link. Choose Add to Server and authorize on a server you manage.',
      'In Discord → User Settings → Advanced, turn on Developer Mode. Right-click a trusted user, server, role or channel and choose Copy ID. Check channel permission overrides. Threads have their own channel IDs.',
      'Test checks the bot identity and access to listed servers and channels. Save, enable, then send a message from an allowed account. If the gateway fails, recheck intents. See the <a href="https://docs.discord.com/developers/quick-start/getting-started">Discord setup guide</a>.'
    ],
    telegram: [
      'Open <a href="https://t.me/BotFather">BotFather</a>, run /newbot and copy the API token. Use a dedicated bot with no webhook or competing poller.',
      'Start a chat with the bot. For a group, add it and use /setprivacy in BotFather if it should read ordinary messages. Use numeric user IDs and signed chat IDs. For a private chat both IDs are the same.',
      'Test, save and enable. Send a text message in the allowed chat.'
    ],
    slack: [
      'Create an app at <a href="https://api.slack.com/apps">Slack Apps</a> for one workspace. Enable Socket Mode and create an app-level token with connections:write.',
      'Under OAuth & Permissions add chat:write and the history scopes for your conversations (channels:history, groups:history or im:history). Subscribe to the matching message.channels, message.groups or message.im bot events under Event Subscriptions.',
      'Install or reinstall the app, copy the xoxb bot token and invite it to the channel. Copy member IDs from profiles and channel IDs from channel details. Test both tokens, save, enable and send a text message.'
    ],
    matrix: [
      'Sign a dedicated Matrix account into your homeserver. Join the unencrypted rooms Mercury should use. Encrypted rooms and media are unsupported.',
      'Use the server HTTPS origin and an access token from the account’s client session. Keep that session active. Enter full user IDs (@name:server) and room IDs (!id:server) from room settings, not aliases.',
      'Test room membership, save and enable. Send a new text message. History before connection is skipped.'
    ],
    mattermost: [
      'In Mattermost → Integrations → Bot Accounts create a bot and copy its access token. Ask an administrator to enable bot accounts if needed.',
      'Enter your HTTPS server origin. Add the bot to the team and channel. Copy the channel ID from channel information and trusted user IDs from the system console. Test, save, enable and send a text message.'
    ]
  };
  const $ = id => document.getElementById(id);
  const node = (tag, text="", cls="") => {
    const el = document.createElement(tag);
    el.textContent = text;
    el.className = cls;
    return el;
  };
  function button(label, run, cls="") {
    const b = node("button", label, cls);
    b.type = "button";
    b.onclick = run;
    return b;
  }
  const status = node("p", "", "status");
  status.setAttribute("role", "status");
  const list = node("div", "", "mercury-options");
  const editor = node("div");
  const connection = node("p", "", "status");
  let snapshot, renderMCP, busy = false;
  async function request(body) {
    const res = await fetch("/api/mercury-settings/bridges", body ?
      {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)} :
      {cache:"no-store"});
    const data = await res.json();
    if (!res.ok) throw new Error(data.error?.message || data.error || "Gateway unavailable");
    return data;
  }
  async function update(action, platform, settings) {
    if (busy) return;
    busy = true;
    const note = editor.querySelector("[role=status]") || status;
    note.textContent = action === "test" ? "Testing connection…" : "Contacting Mercury…";
    const controls = [...document.querySelectorAll(".mercury-options button, .mercury-options fieldset")];
    controls.forEach(c => c.disabled = true);
    try {
      const result = await request(action ? {action,platform,settings} : null);
      if (action === "test") {
        note.textContent = "Verified account " + result.account + ". No messages sent.";
        return;
      }
      snapshot = result;
      renderMCP?.(result.mcp);
      connection.textContent = "Personal host · " + location.host + "   /   Control Room · 127.0.0.1:" + result.registry_port;
      if (action) editor.replaceChildren();
      status.textContent = action === "save" ? "Saved. New bridges start disabled." : "";
      render();
    } catch (e) {
      note.textContent = e.message;
      if (!snapshot) connection.textContent = e.message;
    } finally {
      controls.forEach(c => c.disabled = false);
      busy = false;
    }
  }
  function render() {
    list.replaceChildren();
    for (const [p, row] of Object.entries(snapshot.bridges)) {
      const card = node("section", "", "scope-panel");
      card.append(node("h3", names[p]), node("p", !row.enabled ? "Disabled" :
        row.connected ? "Connected" : "Offline", row.connected ? "online" : "status"));
      if (row.error) card.append(node("p", row.error, "danger"));
      const counts = [(row.allowed_users || []).length + " trusted users"];
      if (row.allowed_roles?.length) counts.push(row.allowed_roles.length + " roles");
      if (row.channels?.length) counts.push(row.channels.length + " conversations");
      if (row.allow_dms) counts.push("Direct messages enabled");
      if (row.server) counts.push(row.server);
      card.append(node("p",counts.join(" · "),"status"));
      const actions = node("div", "", "actions");
      actions.append(button("Edit", () => edit(p)), button(row.enabled ? "Disable" : "Enable",
        () => update(row.enabled ? "disable" : "enable", p)));
      if (row.enabled) actions.append(button("Reconnect", () => update("reconnect", p)));
      actions.append(button("Remove", () => {
        if (confirm("Disconnect " + names[p] + " and remove its saved credentials?")) update("remove",p);
      }, "danger"));
      card.append(actions);
      list.append(card);
    }
    const available = snapshot.platforms.filter(p => !snapshot.bridges[p]);
    if (available.length) {
      const actions = node("section", "", "scope-panel");
      actions.append(node("h3","Add a bridge"));
      const choices = node("div", "", "actions");
      actions.append(choices);
      for (const p of available) choices.append(button("Add " + names[p], () => edit(p)));
      list.append(actions);
    }
  }
  function edit(p) {
    const old = snapshot.bridges[p];
    const card = node("section", "", "scope-panel");
    const fields = node("fieldset");
    const guide = node("details");
    guide.open = !old;
    guide.innerHTML = "<summary>Setup guide</summary><ol>" + guides[p].map(s => "<li>"+s+"</li>").join("") + "</ol>";
    guide.querySelectorAll("a").forEach(a => { a.target="_blank"; a.rel="noopener noreferrer"; });
    card.append(node("h3", (old ? "Edit " : "Connect ") + names[p]), guide,
      node("p","Trusted users can run Mercury tasks. Separate IDs with commas. " +
        (p === "discord" ? "Users and roles grant access independently. Server and channel filters both apply." :
          "Only listed users in listed conversations can send text."), "status"), fields);
    const values = {};
    function input(key, title, type="list") {
      const label = node("label", title);
      const el = node("input");
      el.type = type === "list" ? "text" : type;
      el.name = key;
      el.autocomplete = type === "password" ? "new-password" : "off";
      if (type === "password") el.placeholder = old?.credential ? "Leave blank to keep saved credential" : "Paste token";
      else if (type === "checkbox") {
        el.checked = !!old?.[key];
        label.className = "actions";
      } else el.value = type === "list" ? (old?.[key] || []).join(", ") : old?.[key] || "";
      values[key] = () => type === "checkbox" ? el.checked : type === "list" ?
        el.value.split(/[,\s]+/).filter(Boolean) : el.value.trim();
      label.append(el);
      fields.append(label);
    }
    if (["mattermost","matrix"].includes(p)) input("server","Server · https://chat.example.org","url");
    input("token",p === "matrix" ? "Access token" : "Bot token","password");
    if (p === "slack") input("app_token","App-level token · xapp","password");
    input("allowed_users","Trusted user IDs");
    if (p === "discord") {
      input("allowed_roles","Trusted role IDs");
      input("servers","Server IDs");
      input("channels","Channel or thread IDs · empty allows all in selected servers");
      input("all_servers","Allow all servers when both filters are empty","checkbox");
      input("allow_dms","Allow direct messages from trusted users","checkbox");
      input("home_channel","Startup and shutdown notice channel ID · optional","text");
      input("home_thread","Notice thread ID · optional","text");
    } else input("channels",p === "telegram" ? "Chat IDs" : "Conversation IDs");
    if (p === "discord" && !old) {
      const help = node("p", "Already have an application ID? Copy it from General Information to create an invite here.", "status");
      const id = node("input");
      id.setAttribute("aria-label", "Discord application ID");
      id.placeholder = "Application ID";
      id.inputMode = "numeric";
      const invite = node("a","Invite the bot to your server");
      invite.target = "_blank";
      invite.rel = "noopener noreferrer";
      invite.hidden = true;
      id.oninput = () => {
        invite.hidden = !/^[0-9]{15,20}$/.test(id.value.trim());
        if (!invite.hidden) invite.href = "https://discord.com/oauth2/authorize?" +
          new URLSearchParams({client_id:id.value.trim(),scope:"bot applications.commands",
            permissions:String(1024+2048+65536+2**38)});
      };
      guide.append(help,id,invite);
    }
    const submit = action => update(action,p,Object.fromEntries(Object.entries(values).map(([k,v])=>[k,v()])));
    const actions = node("div", "", "actions");
    actions.append(button("Test connection",()=>submit("test")),
      button(old?.enabled ? "Save and reconnect" : "Save",()=>submit("save")),
      button("Cancel",()=>editor.replaceChildren()));
    const message = node("p","","status");
    message.setAttribute("role","status");
    fields.oninput = () => message.textContent = "";
    fields.append(actions,message);
    editor.replaceChildren(card);
    card.scrollIntoView({block:"start"});
  }
  function mount() {
    if (!document.body.classList.contains("personal-dashboard")) return;
    observer.disconnect();
    const tab = $("btn-open-settings");
    tab.title = "Options";
    tab.setAttribute("aria-label","Options");
    tab.querySelector(".btn-text").textContent = $("settings-heading").textContent = "Options";
    function section(key,title) {
      const selector = '[data-settings-category="'+key+'"]';
      document.querySelector("button"+selector+" span:last-child").textContent = title;
      const panel = document.querySelector("section"+selector);
      const body = node("div","","mercury-options");
      const heading = node("h2",title,"settings-section-title");
      heading.id = panel.getAttribute("aria-labelledby");
      const legacy = node("div");
      legacy.hidden = true;
      legacy.append(...panel.children);
      legacy.querySelector(".settings-section-title").remove();
      panel.append(heading,body,legacy);
      return body;
    }
    const cores = section("cores","Control-Room connection");
    const selects = node("section","","scope-panel");
    selects.append(connection,node("p","Choose Mercury’s chat and agentic cores. Manage models in Control Room.","status"));
    cores.append(selects);
    renderMCP = window.mercuryMCP?.(cores,request);
    const comms = section("providers","Communications");
    comms.append(node("p","One account per platform. All bridges share this Mycelium, cores and skills.","status"),
      button("Refresh status",()=>update()),status,list,editor);
    const controls = ["core-selects","ide-agentic-controls"].map(id => {
      const el = $(id), anchor = document.createComment(id);
      el.before(anchor);
      return {el,anchor};
    });
    function sync() {
      const open = !$("settings-view").hidden;
      for (const {el,anchor} of controls) {
        if (open) selects.append(el);
        else anchor.after(el);
      }
      if (open && !editor.childElementCount) update();
    }
    document.addEventListener("mode-change",sync);
    document.addEventListener("settings-category-change",sync);
    sync();
    setInterval(() => {
      if (!document.hidden && !comms.closest(".settings-section").hidden &&
          !$("settings-view").hidden && !editor.childElementCount && !list.contains(document.activeElement)) {
        update();
      }
    }, 30000);
  }
  const observer = new MutationObserver(mount);
  observer.observe(document.body,{attributes:true,attributeFilter:["class"]});
  mount();
})();

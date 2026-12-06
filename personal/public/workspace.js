"use strict";

const workspaceSelect = element("workspace-select");
const workspaceStates = new Map();
const workspaceSelectionKey = "control-room.selected-workspace";
let workspaceView;
let widgetSourceWorkspaceId;
let monacoEditor;
let changingEditor = false;
let monacoLoading = false;
let renderedFile;

function workspaceUrl(view, route, key, value) {
  return `/api/workspaces/${encodeURIComponent(view.id)}/${route}?${key}=${encodeURIComponent(value)}`;
}

function setWorkspace() {
  workspaceView?.controller.abort();
  const id = workspaceSelect.value;
  try {
    sessionStorage.setItem(workspaceSelectionKey, id);
  } catch {
    // Selection can still be changed when the browser blocks session storage.
  }
  const name = workspaceSelect.selectedOptions[0].textContent;
  if (id && !workspaceStates.has(id)) workspaceStates.set(id, { files: new Map(), directory: "", selected: "" });
  workspaceView = id ? { id, name, state: workspaceStates.get(id), controller: new AbortController() } : null;
  element("files-content").hidden = !id;
  show("files-scope", id ? name : "Choose a workspace to open its files.");
  element("file-query").value = "";
  element("file-path").value = "";
  element("file-create").hidden = true;
  element("search-results").replaceChildren();
  element("file-create").querySelector("button").disabled = false;
  show("file-create-error");
  show("file-open-error");
  renderEditor();
  if (workspaceView) loadFiles(workspaceView, workspaceView.state.directory);
  document.dispatchEvent(new CustomEvent("workspace-change"));
}

function fillWorkspaceOptions(workspaces) {
  const sourceWorkspaces = workspaces.filter(({ controlRoomSource }) => controlRoomSource === true);
  widgetSourceWorkspaceId = sourceWorkspaces.length === 1 ? sourceWorkspaces[0].id : undefined;
  const current = workspaceSelect.value;
  const none = document.createElement("option");
  none.value = "";
  none.textContent = "No workspace";
  workspaceSelect.replaceChildren(none);
  for (const { id, name } of workspaces) {
    const option = document.createElement("option");
    option.value = id;
    option.textContent = name;
    workspaceSelect.append(option);
  }
  if (current && workspaces.some(({ id }) => id === current)) workspaceSelect.value = current;
}

async function loadWorkspaces() {
  try {
    const { workspaces } = await request("/api/workspaces");
    fillWorkspaceOptions(workspaces);
    if (!workspaces.length) {
      show("workspace-library-error", "No workspaces were granted at launch.");
      return;
    }
    let previous;
    try {
      previous = sessionStorage.getItem(workspaceSelectionKey);
    } catch {
      // Start without a workspace when the browser blocks session storage.
    }
    if (previous && workspaces.some(({ id }) => id === previous)) {
      workspaceSelect.value = previous;
      setWorkspace();
    }
  } catch (error) {
    show("workspace-library-error", error.message);
  } finally {
    element("create-widget-chat").disabled = false;
  }
}

async function loadFiles(view, directory, search = "") {
  if (!search) view.state.directory = directory;
  const load = {};
  view.loading = load;
  view.searching = Boolean(search);
  const isCurrent = () => workspaceView === view && view.loading === load;
  show("file-directory", search ? `Search for “${search}”` : directory || "Workspace root");
  show("file-list-error");
  show("file-list-status", "Loading files…");
  const results = element(search ? "search-results" : "file-list");
  results.replaceChildren();
  element("file-up").disabled = !search && !directory;
  try {
    const url = search ? workspaceUrl(view, "search", "q", search) : workspaceUrl(view, "files", "path", directory);
    const { files } = await request(url, { signal: view.controller.signal });
    if (!isCurrent()) return;
    show("file-list-status", files.length ? "" : search ? "No matching files." : "This folder is empty.");
    for (const file of files) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = `tree-item${file.directory ? " tree-folder" : ""}`;
      button.dataset.path = file.path;
      const icon = document.createElement("img");
      icon.className = "tree-icon";
      icon.src = `/original/assets/icons/heroicons_outline/${file.directory ? "folder" : "document-text"}.svg`;
      icon.alt = "";
      const name = document.createElement("span");
      name.className = "tree-name";
      name.textContent = search ? file.path : file.name;
      button.title = file.path;
      button.append(icon, name);
      button.classList.toggle("selected", file.path === view.state.selected);
      button.addEventListener("click", () => {
        if (workspaceView !== view) return;
        if (file.directory) {
          element("file-query").value = "";
          loadFiles(view, file.path);
        } else {
          openFile(view, file.path);
        }
      });
      item.append(button);
      results.append(item);
    }
  } catch (error) {
    if (!isCurrent()) return;
    show("file-list-status");
    show("file-list-error", error.message);
  }
}

function selectedFile() {
  return workspaceView?.state.files.get(workspaceView.state.selected);
}

function currentEditorContext(workspaceId, kind) {
  if (workspaceView?.id !== workspaceId) throw new Error("The selected workspace changed. Choose editor context again.");
  const file = selectedFile();
  const model = monacoEditor?.getModel();
  if (!file || !model || file.model !== model) throw new Error("Open a file in Monaco to attach editor context.");
  let text;
  if (kind === "selection") {
    const selection = monacoEditor.getSelection();
    if (!selection || selection.isEmpty()) throw new Error("Select text in Monaco to attach a selection.");
    text = model.getValueInRange(selection);
  } else {
    text = model.getValue();
  }
  if (!text.trim()) throw new Error("Editor context is empty.");
  if (new TextEncoder().encode(text).length > 12 * 1024) {
    throw new Error("Editor context is larger than 12 KiB. Attach a smaller selection.");
  }
  return { path: file.path, text, kind };
}

function dirty(file) {
  return file.text !== file.savedText;
}

function renderTabs() {
  const tabs = element("file-tabs");
  tabs.replaceChildren();
  if (!workspaceView) return;
  const state = workspaceView.state;
  for (const file of state.files.values()) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.path = file.path;
    button.title = file.path;
    button.className = `tab${dirty(file) ? " dirty" : ""}`;
    const name = document.createElement("span");
    name.className = "tab-name";
    name.textContent = file.path.split("/").at(-1);
    button.append(name);
    if (file.path === state.selected) {
      button.classList.add("active");
      button.setAttribute("aria-current", "true");
    }
    button.addEventListener("click", () => {
      state.selected = file.path;
      renderEditor();
      const currentTab = [...tabs.children].find((tab) => tab.dataset.path === file.path);
      currentTab?.focus();
    });
    tabs.append(button);
  }
}

function renderFileStatus(file) {
  const status = file.saving ? "Saving…" : dirty(file) ? "Unsaved changes" : file.status || "";
  show("file-status", status);
  show("file-error", file.error || "");
  element("file-save").disabled = file.saving || !dirty(file);
  element("file-close").disabled = file.saving;
}

function renderEditor() {
  const file = selectedFile();
  if (file !== renderedFile) {
    renderedFile = file;
    document.dispatchEvent(new CustomEvent("editor-file-change"));
  }
  renderTabs();
  element("editor").hidden = !file;
  element("editor-placeholder").hidden = Boolean(file);
  element("file-tab-actions").hidden = !file;
  for (const button of document.querySelectorAll(".tree-item[data-path]")) {
    button.classList.toggle("selected", button.dataset.path === file?.path);
  }
  if (!file) {
    element("file-text").value = "";
    changingEditor = true;
    monacoEditor?.setModel(null);
    changingEditor = false;
    return;
  }
  show("editor-title", file.path);
  element("file-text").value = file.text;
  if (monacoEditor) {
    changingEditor = true;
    const monaco = window.monaco;
    if (!file.model) {
      file.model = monaco.editor.createModel(file.text, undefined,
        monaco.Uri.from({ scheme: "control-room", authority: workspaceView.id, path: "/" + file.path }));
    }
    monacoEditor.setModel(file.model);
    monacoEditor.layout();
    changingEditor = false;
  }
  renderFileStatus(file);
}

function editFile(text) {
  const file = selectedFile();
  if (!file || changingEditor) return;
  const wasDirty = dirty(file);
  file.text = text;
  if (wasDirty !== dirty(file)) renderTabs();
  renderFileStatus(file);
}

function loadMonaco() {
  if (monacoLoading || monacoEditor) return;
  monacoLoading = true;
  const loader = document.createElement("script");
  loader.src = "/vendor/monaco/vs/loader.js";
  loader.addEventListener("load", () => {
    const amd = window.require;
    if (typeof amd?.config !== "function") return;
    amd.config({ paths: { vs: "/vendor/monaco/vs" } });
    amd(["vs/editor/editor.main"], () => {
      monacoEditor = window.monaco.editor.create(element("monaco-editor"), {
        theme: "vs-dark",
        automaticLayout: true,
        ariaLabel: "File contents",
        minimap: { enabled: false },
        model: null,
      });
      monacoEditor.onDidChangeModelContent(() => editFile(monacoEditor.getValue()));
      element("monaco-editor").hidden = false;
      element("monaco-editor").classList.add("active");
      element("file-text").hidden = true;
      renderEditor();
    }, () => {
      // The textarea remains usable when Monaco is unavailable.
    });
  });
  document.head.append(loader);
}

async function openFile(view, path) {
  const opening = {};
  view.opening = opening;
  show("file-open-error");
  try {
    const state = view.state;
    if (!state.files.has(path)) {
      show("editor-empty", "Opening file…");
      const { text, revision } = await request(workspaceUrl(view, "file", "path", path), { signal: view.controller.signal });
      if (workspaceView !== view || view.opening !== opening) return;
      state.files.set(path, { path, text, revision, savedText: text });
    }
    state.selected = path;
    renderEditor();
    loadMonaco();
  } catch (error) {
    if (workspaceView === view && view.opening === opening) show("file-open-error", error.message);
  } finally {
    if (workspaceView === view && view.opening === opening) show("editor-empty", "Open a text file from the explorer.");
  }
}

async function saveFile() {
  const view = workspaceView;
  const file = selectedFile();
  if (!file || file.saving || !dirty(file)) return;
  const { path, text, revision } = file;
  file.saving = true;
  file.error = "";
  renderFileStatus(file);
  try {
    const result = await request(workspaceUrl(view, "file", "path", path), { method: "PUT", body: { text, revision } });
    file.revision = result.revision;
    file.savedText = text;
    file.status = "File saved.";
  } catch (error) {
    file.error = error.message;
  } finally {
    file.saving = false;
    if (workspaceView?.state === view.state) {
      renderTabs();
      if (selectedFile() === file) renderFileStatus(file);
    }
  }
}

workspaceSelect.addEventListener("change", setWorkspace);
element("file-text").addEventListener("input", (event) => editFile(event.target.value));
element("file-save").addEventListener("click", saveFile);
element("file-close").addEventListener("click", () => {
  const file = selectedFile();
  if (!file || file.saving || (dirty(file) && !window.confirm(`Close ${file.path} and discard unsaved changes?`))) return;
  const state = workspaceView.state;
  state.files.delete(file.path);
  state.selected = [...state.files.keys()].at(-1) || "";
  renderEditor();
  file.model?.dispose();
  if (state.selected) [...element("file-tabs").children].find((tab) => tab.dataset.path === state.selected)?.focus();
});
element("file-search").addEventListener("submit", (event) => {
  event.preventDefault();
  if (workspaceView) loadFiles(workspaceView, workspaceView.state.directory, element("file-query").value.trim());
});
element("file-refresh").addEventListener("click", () => {
  if (!workspaceView) return;
  element("file-query").value = "";
  loadFiles(workspaceView, workspaceView.state.directory);
});
element("file-up").addEventListener("click", () => {
  if (!workspaceView) return;
  const directory = workspaceView.state.directory;
  const parent = workspaceView.searching ? directory : directory.split("/").slice(0, -1).join("/");
  element("file-query").value = "";
  loadFiles(workspaceView, parent);
});
element("file-create").addEventListener("submit", async (event) => {
  event.preventDefault();
  const view = workspaceView;
  const input = element("file-path");
  const path = input.value.trim();
  if (!view || view.creating || !path) return;
  view.creating = true;
  const button = element("file-create").querySelector("button");
  button.disabled = true;
  show("file-create-error");
  try {
    const created = await request(workspaceUrl(view, "file", "path", path), { body: { text: "" } });
    if (workspaceView !== view) return;
    input.value = "";
    loadFiles(view, view.state.directory);
    openFile(view, created.path);
  } catch (error) {
    if (workspaceView === view) show("file-create-error", error.message);
  } finally {
    view.creating = false;
    if (workspaceView === view) button.disabled = false;
  }
});
document.addEventListener("keydown", (event) => {
  if (mode === "files-view" && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "s") {
    event.preventDefault();
    saveFile();
  }
});
window.refreshEditorLayout = () => monacoEditor?.layout();

window.clearStaleWorkspace = () => {
  if (!workspaceSelect.value) return;
  workspaceSelect.value = "";
  setWorkspace();
};
document.addEventListener("mode-change", () => {
  if (mode === "files-view") requestAnimationFrame(window.refreshEditorLayout);
});
loadWorkspaces();

const widgetDialog = element("create-widget-dialog");
const widgetDialogInput = element("create-widget-description-input");

element("create-widget-chat").addEventListener("click", () => {
  show("create-widget-error");
  if (!widgetSourceWorkspaceId || ![...workspaceSelect.options].some(({ value }) => value === widgetSourceWorkspaceId)) {
    show("create-widget-error", "Grant this app’s source folder as a workspace to create a widget.");
    return;
  }
  if (workspaceView?.id !== widgetSourceWorkspaceId) {
    workspaceSelect.value = widgetSourceWorkspaceId;
    setWorkspace();
  }
  setMode("files-view");
  widgetDialogInput.value = "";
  widgetDialog.showModal();
  widgetDialogInput.focus();
});

widgetDialog.addEventListener("close", () => {
  if (widgetDialog.returnValue !== "create") return;
  const description = widgetDialogInput.value.trim().slice(0, 4000);
  widgetDialogInput.value = "";
  if (!description) return;
  startWidgetChat(widgetSourceWorkspaceId, description);
});

const addDialog = element("workspace-add-dialog");
let addPath = "";
let addParent = null;

async function loadFolder(path) {
  show("workspace-add-error");
  try {
    const query = path ? `?path=${encodeURIComponent(path)}` : "";
    const folder = await request(`/api/folders${query}`);
    addPath = folder.path;
    addParent = folder.parent;
    show("workspace-add-path", folder.path);
    element("workspace-add-up").disabled = !folder.parent;
    const list = element("workspace-folder-list");
    list.replaceChildren();
    if (!folder.entries.length) {
      const empty = document.createElement("li");
      empty.className = "status";
      empty.textContent = "No subfolders here.";
      list.append(empty);
    }
    for (const entry of folder.entries) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "tree-item tree-folder";
      button.dataset.path = entry.path;
      const icon = document.createElement("img");
      icon.className = "tree-icon";
      icon.src = "/original/assets/icons/heroicons_outline/folder.svg";
      icon.alt = "";
      const name = document.createElement("span");
      name.className = "tree-name";
      name.textContent = entry.name;
      button.append(icon, name);
      button.addEventListener("click", () => loadFolder(entry.path));
      item.append(button);
      list.append(item);
    }
  } catch (error) {
    addPath = "";
    addParent = null;
    element("workspace-add-up").disabled = true;
    show("workspace-add-error", error.message);
  }
}

element("workspace-add").addEventListener("click", () => {
  show("workspace-add-error");
  addPath = "";
  addParent = null;
  addDialog.showModal();
  loadFolder("");
});

element("workspace-add-up").addEventListener("click", () => {
  if (addParent) loadFolder(addParent);
});

element("workspace-add-home").addEventListener("click", () => loadFolder(""));

element("workspace-add-cancel").addEventListener("click", () => addDialog.close());

element("workspace-add-choose").addEventListener("click", async () => {
  if (!addPath) return;
  const button = element("workspace-add-choose");
  button.disabled = true;
  show("workspace-add-error");
  try {
    const result = await request("/api/workspaces", { body: { path: addPath } });
    fillWorkspaceOptions(result.workspaces);
    workspaceSelect.value = result.workspace.id;
    addDialog.close();
    setWorkspace();
  } catch (error) {
    show("workspace-add-error", error.message);
  } finally {
    button.disabled = false;
  }
});

"use strict";

// Shared attachment controller for both chat composers (personal/plan chat and
// the native agent chat). Handles drag-and-drop, clipboard image paste and a
// file picker, renders removable chips, and resolves each attachment to a short
// note appended to the outgoing question. Images are also inlined as data URLs
// (bounded) so a multimodal model receives the pixels; every attachment is
// uploaded to the loopback host, which returns an on-disk path the agent can
// open when it lives inside a granted workspace.
(() => {
  const MAX_UPLOAD_BYTES = 1024 * 1024;      // hard per-file cap (server enforces the same)
  const MAX_INLINE_IMAGE_BYTES = 600 * 1024; // larger images fall back to a path reference

  function formatSize(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10240 ? 1 : 0)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function readBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const comma = result.indexOf(",");
        resolve(comma >= 0 ? result.slice(comma + 1) : result);
      };
      reader.onerror = () => reject(reader.error || new Error("Could not read the file."));
      reader.readAsDataURL(file);
    });
  }

  function readText(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(reader.error || new Error("Could not read the file."));
      reader.readAsText(file);
    });
  }

  const TEXT_EXTS = new Set(["txt", "md", "markdown", "rst", "csv", "tsv", "json", "yaml", "yml",
    "toml", "ini", "cfg", "conf", "log", "py", "js", "mjs", "ts", "jsx", "tsx", "c", "h", "cpp",
    "hpp", "cc", "java", "go", "rs", "rb", "php", "sh", "bash", "zsh", "sql", "html", "htm",
    "xml", "css", "swift", "kt", "scala", "lua", "pl", "r", "cs", "vue", "svelte", "tex"]);

  function isTextLike(file) {
    const type = file.type || "";
    if (type.startsWith("text/") || type === "application/json") return true;
    if (type.includes("xml") || type.includes("javascript")) return true;
    const name = file.name || "";
    const ext = name.includes(".") ? name.slice(name.lastIndexOf(".") + 1).toLowerCase() : "";
    return TEXT_EXTS.has(ext);
  }

  function create({ form, textarea, chips, picker, input }) {
    const items = []; // { id, file, kind, url }
    let error = "";

    function chip(item) {
      const node = document.createElement("span");
      node.className = "attachment-chip";
      if (item.kind === "image" && item.url) {
        const thumb = document.createElement("img");
        thumb.className = "attachment-thumb";
        thumb.src = item.url;
        thumb.alt = "";
        node.append(thumb);
      }
      const name = document.createElement("span");
      name.className = "attachment-name";
      name.textContent = item.file.name || (item.kind === "image" ? "pasted image" : "file");
      const size = document.createElement("span");
      size.className = "attachment-size";
      size.textContent = formatSize(item.file.size);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "attachment-remove";
      remove.setAttribute("aria-label", `Remove ${name.textContent}`);
      remove.textContent = "\u00d7";
      remove.addEventListener("click", () => removeItem(item.id));
      node.append(name, size, remove);
      return node;
    }

    function render() {
      chips.replaceChildren(...items.map(chip));
      chips.hidden = items.length === 0;
    }

    function removeItem(id) {
      const index = items.findIndex((item) => item.id === id);
      if (index < 0) return;
      const [removed] = items.splice(index, 1);
      if (removed.url) URL.revokeObjectURL(removed.url);
      error = "";
      render();
    }

    function add(fileList) {
      error = "";
      for (const file of fileList || []) {
        if (!file || !file.size) continue;
        if (file.size > MAX_UPLOAD_BYTES) {
          error = `${file.name || "That file"} is too large (max ${formatSize(MAX_UPLOAD_BYTES)}).`;
          continue;
        }
        const kind = file.type.startsWith("image/") ? "image" : "file";
        items.push({ id: crypto.randomUUID(), file, kind, url: kind === "image" ? URL.createObjectURL(file) : "" });
      }
      render();
    }

    async function resolve(workspaceId) {
      if (!items.length) return { note: "", error: "" };
      const lines = [];
      try {
        for (const item of items) {
          const base64 = await readBase64(item.file);
          const uploaded = await request("/api/attachments", {
            body: {
              name: item.file.name || "attachment",
              mime: item.file.type || "application/octet-stream",
              data: base64,
              workspaceId: workspaceId || null,
            },
          });
          if (item.kind === "image" && item.file.size <= MAX_INLINE_IMAGE_BYTES) {
            lines.push(`![${uploaded.name}](data:${uploaded.mime};base64,${base64})`);
          }
          lines.push(`- ${uploaded.name} (${uploaded.mime}, ${formatSize(uploaded.size)}): ${uploaded.path}`);
        }
      } catch (failure) {
        return { note: "", error: failure.message || "Could not attach that file." };
      }
      return { note: `\n\n[Attached files]\n${lines.join("\n")}\n`, error: "" };
    }

    function clear() {
      for (const item of items) if (item.url) URL.revokeObjectURL(item.url);
      items.length = 0;
      error = "";
      render();
    }

    // Read attached files into { name, mime, text|data } for the simple chat
    // route, which extracts/injects the text server-side. Text-like files are
    // sent as plain text; everything else (PDF/DOCX/binary) is sent as base64
    // so the server can try a document extractor and otherwise skip honestly.
    async function resolveFiles() {
      const files = [];
      for (const item of items) {
        const name = item.file.name || "attachment";
        const mime = item.file.type || "";
        try {
          if (isTextLike(item.file)) {
            files.push({ name, mime, text: await readText(item.file) });
          } else {
            files.push({ name, mime, data: await readBase64(item.file) });
          }
        } catch (failure) {
          error = failure.message || `Could not read ${name}.`;
          return { files, error };
        }
      }
      return { files, error: "" };
    }

    if (picker && input) {
      picker.addEventListener("click", () => input.click());
      input.addEventListener("change", () => {
        add(input.files);
        input.value = "";
      });
    }

    if (form) {
      const hasFiles = (event) => event.dataTransfer && [...event.dataTransfer.types].includes("Files");
      form.addEventListener("dragover", (event) => {
        if (!hasFiles(event)) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "copy";
        form.classList.add("drop-target");
      });
      form.addEventListener("dragleave", (event) => {
        if (!form.contains(event.relatedTarget)) form.classList.remove("drop-target");
      });
      form.addEventListener("drop", (event) => {
        if (!hasFiles(event)) return;
        event.preventDefault();
        form.classList.remove("drop-target");
        add(event.dataTransfer.files);
      });
    }

    if (textarea) {
      textarea.addEventListener("paste", (event) => {
        const files = [...(event.clipboardData?.items || [])]
          .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
          .map((item) => item.getAsFile())
          .filter(Boolean);
        if (files.length) {
          event.preventDefault();
          add(files);
        }
      });
    }

    render();
    return { add, resolve, resolveFiles, clear, items, get error() { return error; } };
  }

  window.Attachments = { create };
})();

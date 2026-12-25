"use strict";

// Shared attachment controller for both chat composers (personal/plan chat and
// the native agent chat). Handles drag-and-drop, clipboard image paste and a
// file picker, renders removable chips, and resolves each attachment to a short
// note appended to the outgoing question. Images are also inlined as data URLs
// (bounded) so a multimodal model receives the pixels; every attachment is
// uploaded to the loopback host, which returns an on-disk path the agent can
// open when it lives inside a granted workspace.
(() => {
  // The client's own soft caps, kept in step with the host's limits so an
  // oversized file is flagged before the round-trip. The host still enforces its
  // own hard limit. Align these with a changed host by setting
  // `window.CONTROL_ROOM_ATTACHMENT_LIMITS = { maxUploadBytes, maxInlineImageBytes }`
  // or by passing `limits` to create().
  const DEFAULT_UPLOAD_BYTES = 3 * 1024 * 1024;       // per-file cap the host also enforces
  const DEFAULT_INLINE_IMAGE_BYTES = 2 * 1024 * 1024; // images above this are inlined at reduced size
  const MAX_IMAGE_EDGE = 2048;                        // long-edge target when downscaling

  function attachmentLimits(overrides) {
    const configured = window.CONTROL_ROOM_ATTACHMENT_LIMITS || {};
    const positive = (value) => (typeof value === "number" && value > 0 ? value : 0);
    return {
      uploadBytes: positive(overrides && overrides.maxUploadBytes)
        || positive(configured.maxUploadBytes) || DEFAULT_UPLOAD_BYTES,
      inlineImageBytes: positive(overrides && overrides.maxInlineImageBytes)
        || positive(configured.maxInlineImageBytes) || DEFAULT_INLINE_IMAGE_BYTES,
    };
  }

  // Downscale an oversized image so it fits the inline budget. Returns the
  // original file when it already fits, when it is unusable on a canvas, or
  // when downscaling would not shrink it. Keeps PNG as PNG (crisp screenshots)
  // and re-encodes everything else as JPEG.
  async function fitImage(file, maxBytes) {
    if (!file || !file.type.startsWith("image/") || file.size <= maxBytes) return file;
    let bitmap;
    try {
      bitmap = await createImageBitmap(file);
    } catch {
      return file;
    }
    const type = file.type === "image/png" ? "image/png" : "image/jpeg";
    const long = Math.max(bitmap.width, bitmap.height) || 1;
    try {
      for (let edge = Math.min(MAX_IMAGE_EDGE, long); edge >= 512; edge = Math.round(edge * 0.8)) {
        const scale = Math.min(1, edge / long);
        const w = Math.max(1, Math.round(bitmap.width * scale));
        const h = Math.max(1, Math.round(bitmap.height * scale));
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        canvas.getContext("2d").drawImage(bitmap, 0, 0, w, h);
        const blob = await new Promise((res) => canvas.toBlob(res, type, 0.9));
        if (blob && blob.size <= maxBytes) return new File([blob], file.name || "image", { type });
      }
    } finally {
      bitmap.close && bitmap.close();
    }
    return file;
  }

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

  function create({ form, textarea, chips, picker, input, limits }) {
    const caps = attachmentLimits(limits);
    const items = []; // { id, file, kind, url, tooLarge, limit }
    let error = "";

    // An oversized attachment is never discarded: it stays in the queue, visibly
    // marked, and any send that still carries it is refused by name.
    function oversizeMessage(flagged) {
      const names = flagged.map((item) => `${item.file.name || "a file"} (${formatSize(item.file.size)})`).join(", ");
      return `${names} exceeds the ${formatSize(caps.uploadBytes)} attachment limit. Remove it to send.`;
    }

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
      size.textContent = item.tooLarge
        ? `${formatSize(item.file.size)} \u00b7 over the ${formatSize(item.limit)} limit`
        : formatSize(item.file.size);
      if (item.tooLarge) node.classList.add("attachment-too-large");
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
        const kind = file.type.startsWith("image/") ? "image" : "file";
        const tooLarge = file.size > caps.uploadBytes;
        items.push({
          id: crypto.randomUUID(), file, kind, tooLarge, limit: caps.uploadBytes,
          url: kind === "image" && !tooLarge ? URL.createObjectURL(file) : "",
        });
      }
      render();
    }

    async function resolve(workspaceId, batch = items.slice()) {
      if (!batch.length) return { note: "", error: "" };
      const oversized = batch.filter((item) => item.tooLarge);
      if (oversized.length) return { note: "", error: oversizeMessage(oversized) };
      const lines = [];
      try {
        for (const item of batch) {
          // The file is uploaded exactly as attached; only the inlined copy is
          // bounded, so a large screenshot keeps its full pixels on disk.
          const uploaded = await request("/api/attachments", {
            body: {
              name: item.file.name || "attachment",
              mime: item.file.type || "application/octet-stream",
              data: await readBase64(item.file),
              workspaceId: workspaceId || null,
            },
          });
          if (item.kind === "image") {
            const inline = await fitImage(item.file, caps.inlineImageBytes);
            if (inline.size <= caps.inlineImageBytes) {
              lines.push(`![${uploaded.name}](data:${inline.type || uploaded.mime};base64,${await readBase64(inline)})`);
            }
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
      const oversized = items.filter((item) => item.tooLarge);
      if (oversized.length) return { files: [], error: oversizeMessage(oversized) };
      const files = [];
      for (const item of items) {
        // The simple-chat route extracts/injects the file server-side, so the
        // file travels whole; there is no inline budget to fit here.
        const file = item.file;
        const name = file.name || "attachment";
        const mime = file.type || "";
        try {
          if (isTextLike(file)) {
            files.push({ name, mime, text: await readText(file) });
          } else {
            files.push({ name, mime, data: await readBase64(file) });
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
    return { add, resolve, resolveFiles, clear, removeItem, items, get error() { return error; } };
  }

  window.Attachments = { create };
})();

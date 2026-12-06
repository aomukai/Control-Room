"use strict";

// Shared markdown renderer for Control Room chat turns, widget notes and
// previews. Supports headings, nested lists (including task items), tables,
// blockquotes, fenced code blocks, inline code, bold/italic/strikethrough,
// links, images, horizontal rules and $…$ / $$…$$ math.
//
// Safety: the whole source is HTML-escaped before any markup is produced,
// link and image targets are scheme-filtered, and math is rendered by KaTeX
// with trust disabled, so rendered output cannot inject script.
//
// Optional integrations: window.katex (LaTeX) and window.hljs (syntax
// highlighting). Without them, math stays literal and code renders plain.

(() => {
  const ESCAPE_MAP = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (ch) => ESCAPE_MAP[ch]);

  // Placeholder slots use NUL-delimited indices; source text never contains NUL.
  const slot = (index) => `\u0000${index}\u0000`;
  const SLOT_RE = /\u0000(\d+)\u0000/g;
  const SLOT_LINE_RE = /^ *\u0000\d+\u0000 *$/;

  const SAFE_URL = /^(?:https?:|mailto:)/i;
  const IMAGE_URL = /^(?:https?:|data:image\/)/i;
  const LIST_ITEM_RE = /^( *)([-*+]|\d{1,9}[.)])( +)(.*)$/;
  const BLOCK_START_RE = /^ {0,3}(?:#{1,6}\s|&gt;|(?:[-*+]\s)|(?:\d{1,9}[.)]\s)|```|~~~|-{3,}\s*$|\*{3,}\s*$|_{3,}\s*$)/;
  const TABLE_DELIM_RE = /^ *\|? *:?-+:?(?: *\| *:?-+:?)* *\|? *$/;

  const isBlank = (line) => !line.trim();
  const indentWidth = (line) => (line.match(/^ */)||[""])[0]
    .replace(/\t/g, "    ").length;

  const decodeEntities = (value) => value
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");

  function mathHtml(texEscaped, display) {
    const tex = decodeEntities(texEscaped);
    if (window.katex) {
      try {
        return window.katex.renderToString(tex, {
          displayMode: display,
          throwOnError: false,
          strict: false,
        });
      } catch {
        // Fall through to the literal rendering below.
      }
    }
    const delim = display ? "$$" : "$";
    const cls = display ? "md-math md-math-display" : "md-math";
    return `<span class="${cls}">${delim}${texEscaped}${delim}</span>`;
  }

  function render(source) {
    const text = typeof source === "string" ? source : source == null ? "" : String(source);
    const slots = [];
    const take = (html) => {
      slots.push(html);
      return slot(slots.length - 1);
    };
    const restore = (html) => {
      // Slots may reference earlier slots (math containing code spans);
      // resolve iteratively with a small bound.
      for (let pass = 0; pass < 4 && html.includes("\u0000"); pass += 1) {
        html = html.replace(SLOT_RE, (_, n) => slots[Number(n)] ?? "");
      }
      return html;
    };

    // 1. Fenced code blocks become whole-line slots before anything else.
    let src = extractFences(escapeHtml(text.replace(/\r\n?/g, "\n")), take);

    // 2. Inline code spans: their contents stay literal.
    src = src.replace(/`([^`\n]+?)`/g, (_, code) => take(`<code>${code}</code>`));

    // 3. Backslash escapes of punctuation, so \$ and \* stay literal.
    src = src.replace(/\\([-*"_[\]{}()#+\-.!|~`<>])/g, (_, ch) => take(ch));

    // 4. Display math $$…$$ (may span lines).
    src = src.replace(/\$\$([\s\S]+?)\$\$/g, (_, tex) => take(mathHtml(tex.trim(), true)));

    const blocks = renderBlocks(src, take, restore);
    return restore(blocks);
  }

  function extractFences(src, take) {
    const lines = src.split("\n");
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const open = lines[i].match(/^ {0,3}(`{3,}|~{3,})[ \t]*([^`\n]*?)\s*$/);
      if (!open) {
        out.push(lines[i]);
        i += 1;
        continue;
      }
      const fence = open[1];
      const closeRe = new RegExp(`^ {0,3}${fence[0]}{3,}[ \\t]*$`);
      const language = (open[2].match(/[A-Za-z0-9_+#.-]+/) || [""])[0].toLowerCase();
      const body = [];
      i += 1;
      while (i < lines.length && !closeRe.test(lines[i])) {
        body.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1; // closing fence
      const attr = language ? ` data-language="${language}"` : "";
      out.push(take(`<pre><code${attr}>${body.join("\n")}</code></pre>`));
    }
    return out.join("\n");
  }

  function renderBlocks(src, take, restore) {
    const lines = src.split("\n");
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (isBlank(line)) {
        i += 1;
        continue;
      }
      if (SLOT_LINE_RE.test(line)) {
        out.push(restore(line.trim()));
        i += 1;
        continue;
      }
      const heading = line.match(/^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$/);
      if (heading) {
        const level = heading[1].length;
        out.push(`<h${level}>${inline(heading[2], take, restore)}</h${level}>`);
        i += 1;
        continue;
      }
      if (/^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/.test(line)) {
        out.push("<hr>");
        i += 1;
        continue;
      }
      if (/^ {0,3}&gt;/.test(line)) {
        const buf = [];
        while (i < lines.length) {
          const quoted = lines[i];
          if (/^ {0,3}&gt;/.test(quoted)) {
            buf.push(quoted.replace(/^ {0,3}&gt; ?/, ""));
            i += 1;
          } else if (!isBlank(quoted) && buf.length && !BLOCK_START_RE.test(quoted)) {
            buf.push(quoted); // lazy continuation
            i += 1;
          } else {
            break;
          }
        }
        out.push(`<blockquote>${renderBlocks(buf.join("\n"), take, restore)}</blockquote>`);
        continue;
      }
      if (LIST_ITEM_RE.test(line)) {
        const list = parseList(lines, i, take, restore);
        out.push(list.html);
        i = list.next;
        continue;
      }
      if (line.includes("|") && i + 1 < lines.length
          && lines[i + 1].includes("-") && TABLE_DELIM_RE.test(lines[i + 1])) {
        const header = splitRow(line);
        const aligns = splitRow(lines[i + 1]).map((cell) => {
          const left = cell.startsWith(":");
          const right = cell.endsWith(":");
          return left && right ? "center" : right ? "right" : left ? "left" : "";
        });
        i += 2;
        const rows = [];
        while (i < lines.length && !isBlank(lines[i]) && lines[i].includes("|")) {
          rows.push(splitRow(lines[i]));
          i += 1;
        }
        out.push(renderTable(header, aligns, rows, take, restore));
        continue;
      }
      const buf = [line];
      i += 1;
      while (i < lines.length && !isBlank(lines[i]) && !SLOT_LINE_RE.test(lines[i])
          && !BLOCK_START_RE.test(lines[i]) && !startsTable(lines, i)) {
        buf.push(lines[i]);
        i += 1;
      }
      out.push(`<p>${inline(buf.join("\n"), take, restore)}</p>`);
    }
    return out.join("\n");
  }

  function startsTable(lines, i) {
    return lines[i].includes("|") && i + 1 < lines.length
      && lines[i + 1].includes("-") && TABLE_DELIM_RE.test(lines[i + 1]);
  }

  function splitRow(line) {
    return line
      .replace(/\\\|/g, "\u0001")
      .replace(/^ *\|/, "")
      .replace(/\| *$/, "")
      .split("|")
      .map((cell) => cell.replace(/\u0001/g, "|").trim());
  }

  function renderTable(header, aligns, rows, take, restore) {
    const cell = (tag, content, align) => {
      const style = align ? ` style="text-align:${align}"` : "";
      return `<${tag}${style}>${inline(content, take, restore)}</${tag}>`;
    };
    const head = header.map((content, idx) => cell("th", content, aligns[idx] || "")).join("");
    const body = rows.map((row) => {
      const cells = header.map((_, idx) => cell("td", row[idx] ?? "", aligns[idx] || "")).join("");
      return `<tr>${cells}</tr>`;
    }).join("");
    return `<div class="md-table-wrap"><table><thead><tr>${head}</tr></thead>`
      + `<tbody>${body}</tbody></table></div>`;
  }

  function parseList(lines, start, take, restore) {
    const baseIndent = indentWidth(lines[start]);
    const segments = [];
    let segment = null;
    let current = null;
    let i = start;
    const flushItem = () => {
      if (current) {
        segment.items.push(current);
        current = null;
      }
    };
    while (i < lines.length) {
      const line = lines[i];
      if (isBlank(line)) {
        let j = i;
        while (j < lines.length && isBlank(lines[j])) j += 1;
        if (j >= lines.length) break;
        if (LIST_ITEM_RE.test(lines[j]) && indentWidth(lines[j]) >= baseIndent) {
          i = j;
          continue;
        }
        if (current && indentWidth(lines[j]) > baseIndent) {
          while (i < j) {
            current.lines.push("");
            i += 1;
          }
          continue;
        }
        break;
      }
      const marker = line.match(LIST_ITEM_RE);
      const indent = indentWidth(line);
      if (marker && indent === baseIndent) {
        const kind = /\d/.test(marker[2]);
        if (!segment || segment.ordered !== kind) {
          flushItem();
          if (segment) segments.push(segment);
          segment = {
            ordered: kind,
            start: kind ? Number(marker[2].replace(/\D/g, "")) : 1,
            items: [],
          };
        }
        flushItem();
        current = {
          lines: [marker[4]],
          contentIndent: indent + marker[2].length + marker[3].length,
        };
        i += 1;
        continue;
      }
      if (current && (indent >= current.contentIndent || (marker && indent > baseIndent))) {
        current.lines.push(line);
        i += 1;
        continue;
      }
      if (current && !marker && !BLOCK_START_RE.test(line)) {
        current.lines.push(line); // lazy continuation
        i += 1;
        continue;
      }
      break;
    }
    flushItem();
    if (segment) segments.push(segment);
    const html = segments.map((seg) => {
      const tag = seg.ordered ? "ol" : "ul";
      const startAttr = seg.ordered && seg.start !== 1 ? ` start="${seg.start}"` : "";
      const items = seg.items.map((item) => renderListItem(item, take, restore)).join("");
      return `<${tag}${startAttr}>${items}</${tag}>`;
    }).join("");
    return { html, next: i };
  }

  function renderListItem(item, take, restore) {
    const lines = item.lines;
    let dedent = item.contentIndent;
    for (let k = 1; k < lines.length; k += 1) {
      if (!isBlank(lines[k])) dedent = Math.min(dedent, indentWidth(lines[k]));
    }
    const content = lines.map((line, k) => (k === 0
      ? line
      : line.slice(Math.min(dedent, indentWidth(line)))));
    let taskHtml = "";
    let body = content;
    const task = content[0].match(/^\[([ xX])\]\s+(.*)$/);
    if (task) {
      const checked = task[1].toLowerCase() === "x" ? " checked" : "";
      taskHtml = `<input type="checkbox" disabled${checked}> `;
      body = [task[2], ...content.slice(1)];
    }
    let nested = -1;
    for (let k = 1; k < body.length; k += 1) {
      if (LIST_ITEM_RE.test(body[k])) {
        nested = k;
        break;
      }
    }
    const pre = body.slice(0, nested === -1 ? body.length : nested);
    const textHtml = pre.length ? inline(pre.join("\n"), take, restore) : "";
    const nestedHtml = nested === -1
      ? ""
      : parseList(body.slice(nested), 0, take, restore).html;
    const cls = task ? ' class="md-task"' : "";
    return `<li${cls}>${taskHtml}${textHtml}${nestedHtml}</li>`;
  }

  function inline(text, take, restore) {
    let html = text;
    // Inline math; display math was extracted earlier.
    html = html.replace(/\$(?![\s$])([^$\n]+?)(?<![\s\\])\$(?!\d)/g, (_, tex) => take(mathHtml(tex, false)));
    // Images, then links; unsafe schemes stay literal text.
    html = html.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;[^&]*&quot;)?\)/g,
      (full, alt, url) => (IMAGE_URL.test(url)
        ? take(`<img src="${url}" alt="${alt}" loading="lazy">`)
        : full));
    html = html.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;[^&quot;]*&quot;)?\)/g,
      (full, label, url) => (SAFE_URL.test(url)
        ? take(`<a href="${url}" target="_blank" rel="noopener noreferrer">`
          + `${inline(label, take, restore)}</a>`)
        : full));
    html = html.replace(/&lt;(https?:\/\/[^\s&]+)&gt;/g,
      (full, url) => take(`<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`));
    // Emphasis.
    html = html.replace(/\*\*(?!\s)([^*]+?)(?<!\s)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/__(?!\s)([^_]+?)(?<!\s)__/g, "<strong>$1</strong>");
    html = html.replace(/(^|[^*\w])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![*\w])/g, "$1<em>$2</em>");
    html = html.replace(/(^|[^_\w])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w])/g, "$1<em>$2</em>");
    html = html.replace(/~~(?!\s)([^~]+?)(?<!\s)~~/g, "<del>$1</del>");
    // Chat-style soft breaks.
    html = html.replace(/\n/g, "<br>\n");
    return restore(html);
  }

  function renderInto(element, text) {
    element.innerHTML = render(text);
    highlight(element);
  }

  function highlight(root) {
    const hljs = window.hljs;
    if (!hljs) return;
    for (const code of root.querySelectorAll("pre > code[data-language]")) {
      const language = code.getAttribute("data-language");
      if (!hljs.getLanguage(language)) continue;
      code.innerHTML = hljs.highlight(code.textContent, { language }).value;
      code.classList.add("hljs");
    }
  }

  window.Markdown = { render, renderInto };
})();

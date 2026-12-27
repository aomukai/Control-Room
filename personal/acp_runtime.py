"""ACP v1 stdio client for explicitly configured local coding agents."""

import json
import logging
import os
import sys
import re
import shutil
import sqlite3
import subprocess
import stat
import time
import threading
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from uuid import uuid4

import agent_stderr
import rollover
from agent_sandbox import NativeLaunch, direct_launch, execution_mode, sandbox_command
from yolo import yolo_enabled
from assistant_provider import _split_inline_images, MAX_INLINE_IMAGE_BASE64, loopback_base_url
from memories import InputError, checked_path, clean_text, MAX_MESSAGE_BYTES
from omp_catalog import OmpCatalog, KEY_ENV as PROVIDER_KEY_ENV
from omp_tunnel import prepare_tunnel
from zvec_grep import mcp_server as _zvec_grep_mcp
from native_runtime import (Runtime, _AppServer, DISPLAY_MESSAGE_CHARS, MAX_EVENTS, TURN_TIMEOUT,
                            TIMEOUT_EXTENSION, MAX_TIMEOUT_RECOVERIES, TIME_WARNING_SECONDS,
                            TIME_FINAL_WARNING_SECONDS, timeout_warning, time_warning,
                            CANCEL_TIMEOUT, TERMINAL, CONTINUATION_QUESTION, CONVERSATION_PROFILE,
                            _Approval)
from runtime_discovery import RUNTIME_ID, RuntimeSettings, custom_row, discovered, executable
from transcript import render_records, transcript_records

logger = logging.getLogger(__name__)

# Windows has no dir_fd, O_NOFOLLOW/O_DIRECTORY/O_NONBLOCK or os.pread. The OMP
# session readers below use descriptor-relative traversal on POSIX and a checked
# path walk on Windows (refusing symlinks and other reparse points).
_WINDOWS = sys.platform == "win32"
_WINDOWS_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _windows_untrusted_name(name):
    return (not isinstance(name, str) or name in ("", ".", "..")
            or "/" in name or "\\" in name)


def _windows_plain_file(info):
    """A Windows file entry that is one regular file and not a link/reparse point."""
    return (not stat.S_ISLNK(info.st_mode)
            and not (getattr(info, "st_file_attributes", 0) & _WINDOWS_REPARSE)
            and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)


def _windows_checked_dir(root, parts):
    """Walk parts below root on Windows without following symlinks or junctions."""
    current = Path(root)
    try:
        for part in (None, *parts):
            if part is not None:
                if _windows_untrusted_name(part):
                    return None
                current = current / part
            info = os.lstat(current)
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & _WINDOWS_REPARSE
                    or not stat.S_ISDIR(info.st_mode)):
                return None
        return current
    except OSError:
        return None


# Mid-turn steering extension (claude-agent-acp / codex-acp; ACP spec proposal
# `session/inject`, still open). Advertised via top-level `_meta.steering.supported`
# in the `initialize` response; params carry {sessionId, prompt: ContentBlock[]}.
# Delivery defaults to the steering queue (lands at the turn's next step); the
# `_meta.steering.queue: "followUp"` variant would route to the next-turn queue.
SESSION_STEERING_METHOD = "_session/steering"
MAX_STEERS = 16


class ACPConnection(_AppServer):
    host_paths = None

    def send(self, message):
        super().send({"jsonrpc": "2.0", **message})


def _tool_name(update):
    """A short, human label for an ACP tool call."""
    for key in ("title", "kind"):
        value = update.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:512]
    return "Agent tool"


def _tool_category(update):
    """A coarse bucket for a tool call, for the live activity counter.

    ACP surfaces a built-in ``kind`` (read/edit/execute/search/fetch/think/…),
    but MCP tools — the ``mind_memory`` recall server and ``zvec_grep`` search —
    arrive as ``other``, so sniff the title and raw input as well. Best-effort
    by design: the strip still counts every call; the category only decides the
    icon (memory/search/edit/run/read/other)."""
    kind = str(update.get("kind") or "").strip().lower()
    title = str(update.get("title") or "").strip().lower()
    raw = update.get("rawInput")
    try:
        raw_text = json.dumps(raw, ensure_ascii=False).lower() if raw is not None else ""
    except (TypeError, ValueError, RecursionError):
        raw_text = ""
    haystack = f"{title} {raw_text}"
    if "mind_memory" in haystack or "recall" in haystack:
        return "memory"
    if kind == "search" or any(token in haystack for token in ("zvec", "grep", "search", "glob", "find")):
        return "search"
    if kind == "edit" or any(token in haystack for token in ("write", "edit", "patch", "apply")):
        return "edit"
    if kind == "execute" or any(token in haystack for token in ("bash", "shell", "run", "exec")):
        return "run"
    if kind == "read" or "read" in haystack:
        return "read"
    return "other"


def _tool_detail(update):
    """A one-line detail (paths + arguments) for the activity panel."""
    parts = []
    locations = update.get("locations")
    if isinstance(locations, list):
        paths = []
        for loc in locations:
            path = loc.get("path") if isinstance(loc, dict) else None
            if isinstance(path, str):
                paths.append(path)
        if paths:
            parts.append("\n".join(paths[:8])[:800])
    raw = update.get("rawInput")
    if isinstance(raw, dict) and raw:
        try:
            parts.append(json.dumps(raw, ensure_ascii=False, sort_keys=True)[:800])
        except (TypeError, ValueError, RecursionError):
            pass
    elif isinstance(raw, str) and raw.strip():
        parts.append(raw.strip()[:800])
    return "\n".join(parts)[:1600]


def _task_items(raw):
    """The task items (name, agent, objective) of a `task` tool call's rawInput."""
    if not isinstance(raw, dict):
        return []
    items = raw.get("tasks")
    if not isinstance(items, list):
        items = [raw]
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name") if isinstance(item.get("name"), str) else item.get("id")
        agent = item.get("agent") if isinstance(item.get("agent"), str) else None
        task = item.get("task")
        out.append({"name": name if isinstance(name, str) else None, "agent": agent,
                    "objective": (task if isinstance(task, str) else "")[:4000]})
    return out


_TASK_RESULT_ENVELOPE = re.compile(r'<task-result\b[^>]*\bstatus="([^"]*)"', re.IGNORECASE)


def _settle(status_text):
    """Normalise a task-result status attribute: 'failed (exit 1)' -> ('failed', 1)."""
    if not isinstance(status_text, str):
        return None, None
    head = status_text.strip().lower()
    code = re.search(r"exit\s+(-?\d+)", head)
    if head.startswith("completed"):
        return "completed", int(code.group(1)) if code else None
    if head.startswith("aborted") or head.startswith("cancelled"):
        return "aborted", int(code.group(1)) if code else None
    if head.startswith("failed"):
        return "failed", int(code.group(1)) if code else None
    if head.startswith("running"):
        return "running", None
    return None, None


class _OmpDelegations:
    """Read subagent executions from the OMP root session store.

    OMP's `task` tool spawns named background agents in parallel (job id = task
    name). The root session JSONL records the spawn (agent, model role,
    objective) and later `wait` snapshots record each job's status, the model
    the runtime actually resolved, timing and result envelope. Each subagent
    keeps its own transcript beside the root session as <stem>/<job>.jsonl with
    <job>.md as its final report. A missing piece is reported as missing; an
    observed model only comes from what OMP reported.
    """

    TRANSCRIPT_LIMIT = 20000
    MAX_SESSION_BYTES = 64 * 1024 * 1024

    def __init__(self, root, runtime, chat, sid):
        self.root = root
        self.parts = ("acp-profiles", runtime, chat, ".omp", "agent", "sessions", "--workspace--")
        self.sid = sid

    def _sessions_dir(self):
        if not re.fullmatch(r"[a-f0-9-]{36}", self.sid or "") or any(
                p in ("", ".", "..") or "/" in p or "\\" in p for p in self.parts):
            return None
        if _WINDOWS:
            return _windows_checked_dir(self.root, self.parts)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        try:
            fd = os.open(self.root, flags)
            try:
                for part in self.parts:
                    nxt = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = nxt
            except OSError:
                os.close(fd)
                raise
            return fd
        except OSError:
            return None

    @staticmethod
    def _read_regular(fd, name, limit):
        if _windows_untrusted_name(name):
            return None
        if not isinstance(fd, int):
            try:
                path = Path(fd) / name
                info = os.lstat(path)
                if not _windows_plain_file(info) or info.st_size > limit:
                    return None
                file = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            except OSError:
                return None
            try:
                st = os.fstat(file)
                if not _windows_plain_file(st) or st.st_size > limit:
                    return None
                chunks, remaining = [], st.st_size
                while remaining > 0:
                    chunk = os.read(file, min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                return b"".join(chunks)
            except OSError:
                return None
            finally:
                os.close(file)
        try:
            file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError:
            return None
        try:
            st = os.fstat(file)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
                return None
            return os.pread(file, st.st_size, 0)
        except OSError:
            return None
        finally:
            os.close(file)

    def records(self):
        """Return [{record, question, answer}] for this turn's subagent runs."""
        dirfd = self._sessions_dir()
        if dirfd is None:
            return []
        artfd = None
        try:
            names = [n for n in os.listdir(dirfd) if n.endswith("_" + self.sid + ".jsonl")]
            if len(names) != 1:
                return []
            data = self._read_regular(dirfd, names[0], self.MAX_SESSION_BYTES)
            if data is None:
                return []
            stem = names[0][: -len(".jsonl")]
            if isinstance(dirfd, int):
                try:
                    artfd = os.open(stem, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=dirfd)
                except OSError:
                    artfd = None
            else:
                artfd = _windows_checked_dir(dirfd, (stem,))
            return self._parse(data, artfd)
        except OSError:
            return []
        finally:
            if isinstance(artfd, int):
                os.close(artfd)
            if isinstance(dirfd, int):
                os.close(dirfd)

    def _parse(self, data, artfd):
        rows = []
        for raw in data.split(b"\n"):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        # Scope to the current turn: everything after the last user prompt.
        start = 0
        for index, row in enumerate(rows):
            if (row.get("type") == "message" and isinstance(row.get("message"), dict)
                    and row["message"].get("role") == "user"):
                start = index + 1
        calls, jobs, order = {}, {}, []
        for row in rows[start:]:
            if row.get("type") != "message":
                continue
            msg = row.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if msg.get("role") == "assistant" and isinstance(content, list):
                for part in content:
                    if (isinstance(part, dict) and part.get("type") == "toolCall"
                            and part.get("name") == "task"):
                        tid = part.get("id")
                        args = part.get("arguments")
                        items = [item for item in self._args(args)]
                        if isinstance(tid, str) and items:
                            calls[tid] = items
            elif msg.get("role") == "toolResult":
                details = msg.get("details")
                if not isinstance(details, dict):
                    continue
                tid = msg.get("toolCallId")
                if tid in calls:
                    self._spawned(calls[tid], msg.get("toolName"), tid, details, jobs, order)
                self._waited(details, jobs)
        out = []
        for jid in order:
            job = jobs[jid]
            text, available, observed_session = self._transcript(artfd, jid, job)
            question = job.get("objective") or ("Subagent task: " + jid)
            out.append({"job": job, "question": question, "answer": text,
                        "transcript": available, "observedSessionId": observed_session})
        return out

    @staticmethod
    def _args(raw):
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return []
        return _task_items(raw)

    @staticmethod
    def _spawned(items, tool_name, tid, details, jobs, order):
        progress = details.get("progress")
        if isinstance(progress, list):
            for entry in progress:
                if not isinstance(entry, dict):
                    continue
                jid = entry.get("id")
                if not isinstance(jid, str) or not jid:
                    continue
                index = entry.get("index")
                item = items[index] if isinstance(index, int) and 0 <= index < len(items) else {}
                if jid not in jobs:
                    order.append(jid)
                jobs[jid] = {
                    "executionId": jid,
                    "toolCallId": tid,
                    "role": entry.get("agent") or item.get("agent"),
                    "modelRole": entry.get("modelRole") if isinstance(entry.get("modelRole"), str) else None,
                    "objective": item.get("objective") or (entry.get("task") if isinstance(entry.get("task"), str) else ""),
                    "agentSource": entry.get("agentSource") if isinstance(entry.get("agentSource"), str) else None,
                    "status": entry.get("status") if isinstance(entry.get("status"), str) else "running",
                }
        results = details.get("results")
        if isinstance(results, list):
            for entry in results:
                if not isinstance(entry, dict):
                    continue
                jid = entry.get("id")
                if not isinstance(jid, str) or not jid:
                    continue
                index = entry.get("index")
                item = items[index] if isinstance(index, int) and 0 <= index < len(items) else {}
                if jid not in jobs:
                    order.append(jid)
                job = jobs.setdefault(jid, {"executionId": jid, "toolCallId": tid})
                job.setdefault("role", entry.get("agent") or item.get("agent"))
                job.setdefault("objective", item.get("objective") or "")
                job["status"], code = _settle(entry.get("status")) if isinstance(entry.get("status"), str) else (None, None)
                if job["status"] is None:
                    job["status"] = "failed" if entry.get("error") else "completed"
                if entry.get("exitCode") is not None:
                    job["exitCode"] = entry.get("exitCode")
                elif code is not None:
                    job["exitCode"] = code
                for src, dst in (("model", "resolvedModel"), ("modelIdentity", "observedIdentity")):
                    if isinstance(entry.get(src), str):
                        job[dst] = entry[src]

    @staticmethod
    def _waited(details, jobs):
        listing = details.get("jobs")
        if not isinstance(listing, list):
            return
        for entry in listing:
            if not isinstance(entry, dict) or entry.get("type") != "task":
                continue
            jid = entry.get("id")
            job = jobs.get(jid) if isinstance(jid, str) else None
            if job is None:
                continue
            status = entry.get("status")
            if isinstance(status, str) and status in ("completed", "failed", "running", "aborted", "cancelled"):
                job["status"] = "aborted" if status == "cancelled" else status
            for src, dst in (("resolvedModel", "resolvedModel"), ("resolvedModelIdentity", "observedIdentity"),
                             ("resolvedThinkingLevel", "thinkingLevel"), ("durationMs", "durationMs"),
                             ("settledAtMs", "settledAtMs"), ("requests", "requests")):
                if isinstance(entry.get(src), (int, float, str)) and entry.get(src) is not None:
                    job[dst] = entry[src]
            envelope = entry.get("errorText") if isinstance(entry.get("errorText"), str) else entry.get("resultText")
            if isinstance(envelope, str):
                match = _TASK_RESULT_ENVELOPE.search(envelope)
                if match:
                    settled, code = _settle(match.group(1))
                    if settled in ("completed", "failed", "aborted"):
                        job["status"] = settled
                    if code is not None:
                        job["exitCode"] = code
            if job.get("status") == "failed":
                error = entry.get("errorText")
                if isinstance(error, str) and error:
                    job["error"] = error[:600]

    def _transcript(self, artfd, jid, job):
        if artfd is None:
            return "", False, None
        if not (isinstance(jid, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", jid)
                and ".." not in jid):
            return "", False, None
        raw = self._read_regular(artfd, jid + ".jsonl", 16 * 1024 * 1024)
        observed_session = None
        if raw is not None:
            rows = []
            for line in raw.split(b"\n"):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
            observed_session, records = transcript_records(rows)
            rendered = render_records(records, limit=self.TRANSCRIPT_LIMIT,
                                      tool_limit=200, message_limit=600)
            if rendered:
                return rendered, True, observed_session
        report = self._read_regular(artfd, jid + ".md", 1024 * 1024)
        if report is not None:
            content = report.decode("utf-8", "replace").strip()
            if content:
                return ("Subagent transcript was not available; its final report:\n" + content)[
                    : self.TRANSCRIPT_LIMIT], False, observed_session
        return "", False, observed_session



def _bun_script_launch(command):
    """Resolve the Bun interpreter when an ACP command is a Bun script.

    The standalone ``omp`` binary is an ELF that embeds Bun and needs nothing
    extra. An npm-installed ``omp`` is a Bun script (``#!/usr/bin/env bun``);
    inside the sandbox PATH has no host Bun and the script's package tree must
    be mounted. Returns ``(bun, mounts, argv_prefix)`` or ``None`` for ELF.
    """
    resolved = Path(command).resolve(strict=True)
    with resolved.open("rb") as executable:
        head = executable.read(256)
    if head.startswith(b"\x7fELF"):
        return None
    shebang = head.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
    if not shebang.startswith("#!") or "bun" not in shebang.casefold():
        return None
    bun = shutil.which("bun")
    if not bun:
        raise ValueError("This Oh My Pi installation is a Bun script; install Bun 1.4.4+ or the standalone omp executable.")
    root = None
    for parent in resolved.parents:
        if parent.name == "node_modules":
            root = parent
    if root is not None:
        relative = resolved.relative_to(root)
        mounts = [(root, "/runtime/node_modules")]
        script = "/runtime/node_modules/" + relative.as_posix()
    else:
        mounts = [(resolved.parent, "/runtime/omp")]
        script = "/runtime/omp/" + resolved.name
    return bun, mounts, [script]



class _OmpUsage:
    """ACP can emit usage only at agent_end. Sample the active root session,
    never a subagent or another conversation. Ignore incomplete JSONL writes."""
    def __init__(self, root, runtime, chat, sid):
        self.root = root
        self.parts = ("acp-profiles", runtime, chat, ".omp", "agent", "sessions", "--workspace--")
        self.sid = sid
        self.signature = None

    def sample(self):
        if not re.fullmatch(r"[a-f0-9-]{36}", self.sid or "") or any(
                p in ("", ".", "..") or "/" in p or "\\" in p for p in self.parts):
            return None
        try:
            if _WINDOWS:
                directory = _windows_checked_dir(self.root, self.parts)
                if directory is None:
                    return None
                names = [n for n in os.listdir(directory) if n.endswith("_" + self.sid + ".jsonl")]
                if len(names) != 1:
                    return None
                path = directory / names[0]
                if not _windows_plain_file(os.lstat(path)):
                    return None
                file = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            else:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
                fd = os.open(self.root, flags)
                try:
                    for part in self.parts:
                        nxt = os.open(part, flags, dir_fd=fd)
                        os.close(fd)
                        fd = nxt
                    names = [n for n in os.listdir(fd) if n.endswith("_" + self.sid + ".jsonl")]
                    if len(names) != 1:
                        return None
                    file = os.open(names[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                finally:
                    os.close(fd)
            try:
                st = os.fstat(file)
                sign = (st.st_ino, st.st_size, st.st_mtime_ns)
                if self.signature == sign or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    return None
                offset = max(0, st.st_size - 512 * 1024)
                if _WINDOWS:
                    os.lseek(file, offset, os.SEEK_SET)
                    chunks, remaining = [], st.st_size - offset
                    while remaining > 0:
                        chunk = os.read(file, min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    data = b"".join(chunks)
                else:
                    data = os.pread(file, st.st_size - offset, offset)
                self.signature = sign
            finally:
                os.close(file)
            for line in reversed(data.split(b"\n")[int(bool(offset)):-1]):
                if b'"usage"' not in line:
                    continue
                row = json.loads(line)
                msg = row.get("message") or {}
                if row.get("type") == "message" and msg.get("role") == "assistant":
                    used = (msg.get("usage") or {}).get("totalTokens")
                    return used if type(used) is int and used > 0 else None
        except (OSError, ValueError, AttributeError, RecursionError):
            pass
        return None


def _redirect_card_provider(document, endpoint, key_env, base_url):
    """Point the card's own provider at the bridge, and leave every other one alone.

    The card profile names its provider by the shared ``key_env``; a delegated
    provider has its own key env and stays on its real endpoint."""
    from identity_bridge import CAPABILITY_ENV
    providers = document.get("providers") if isinstance(document, dict) else None
    if not isinstance(providers, dict):
        return False
    for profile in providers.values():
        if (isinstance(profile, dict) and profile.get("baseUrl") == endpoint
                and profile.get("apiKey") == key_env):
            profile["baseUrl"] = base_url
            profile["apiKey"] = CAPABILITY_ENV
            return True
    return False


def _redirect_opencode_provider(document, endpoint, key_env, base_url):
    """Point a card's OpenCode provider at the bridge, leaving every other one alone."""
    from identity_bridge import CAPABILITY_ENV
    providers = document.get("providers") if isinstance(document, dict) else None
    if not isinstance(providers, dict):
        return False
    for profile in providers.values():
        if not isinstance(profile, dict):
            continue
        settings = profile.get("settings")
        if (isinstance(settings, dict) and settings.get("baseURL") == endpoint
                and profile.get("env") == [key_env]):
            settings["baseURL"] = base_url
            profile["env"] = [CAPABILITY_ENV]
            return True
    return False


class ACPRuntime(Runtime):
    # An ACP agent runs inside the same Bubblewrap sandbox as the native runtime,
    # so a conversation's execution grant is enforced at that boundary: the
    # granted workspace is bound read-only or read-write, and the runtime's own
    # permission requests are routed to the host instead of auto-granted. Without
    # Bubblewrap there is no boundary to enforce a grant, so the profile is
    # refused deterministically here rather than run on prompt-level trust.
    _approval_supported = True
    _turn_error = "The ACP agent could not complete this turn. Check its executable, model and isolated settings."

    def __init__(self, root, conversations, config, notifier=None):
        super().__init__(root, conversations=conversations, runtime_name=config["name"],
                         runtime_id=config["id"], notifier=notifier)
        self.config = config
        self._database = root / f"acp-{config['id']}.sqlite3"
        self.workbench = None

    @property
    def supports_conversation(self):
        """A conversation needs a sandbox boundary for its execution grant.

        The grant is enforced by the sandbox bind and the host's approval
        routing, never by prompt text, so the profile is offered only where that
        boundary exists: Linux with Bubblewrap. Elsewhere it is refused, not run
        with the grant silently ignored."""
        return sys.platform == "linux" and shutil.which("bwrap") is not None

    def _command(self):
        return self.config["command"]

    def _selected_effort(self, provider, model, effort, core_preset):
        if self.config.get("subscription"):
            if not plan_omp(core_preset) or core_preset["id"] != self.config["subscription"] or model != self.config["model"]:
                raise ValueError("The subscription card changed.")
            return super()._selected_effort(provider, model, effort, {**core_preset, "runtimeId": self._runtime_id})
        if omp_card(core_preset):
            selector = f"{core_preset['endpoint']}/{core_preset['model']}"
            if (self.config["binding"][2] != [selector, self.config.get("endpoint")]
                    or provider != "configured" or model is not None):
                raise ValueError("The selected card does not match the Oh My Pi profile.")
            # ACP gets the model from its isolated profile, not a Codex override.
            core_preset = {**core_preset, "runtimeId": self._runtime_id, "provider": provider, "model": None}
        elif opencode_card(core_preset):
            if (self.config.get("cardId") != core_preset.get("id")
                    or provider != "configured" or model is not None):
                raise ValueError("The selected card does not match the OpenCode profile.")
            # ACP gets the model from its isolated OpenCode config, not a Codex override.
            core_preset = {**core_preset, "runtimeId": self._runtime_id, "provider": provider, "model": None}
        return super()._selected_effort(provider, model, effort, core_preset)

    def _configured_binding(self):
        return self.config["binding"]

    def _execution_metadata(self, provider, model, effort):
        return {"model": self.config.get("model"), "modelProvider": self.config.get("modelProvider"),
                "effort": effort}

    _cleanup_kind = "acp"

    def _profile_path(self, session):
        return self._data_root / "acp-profiles" / self.config["id"] / session.conversation

    def _delegation_records(self, session, state):
        """Finalise this turn's subagent executions into delegation records.

        Reads the OMP root session JSONL (the runtime's own record of `task`
        spawns and `wait` snapshots) plus each subagent's own transcript. The
        observed model is the runtime's report; when OMP reports none it stays
        unknown and is never guessed from configuration. Transcript text is
        stashed on the session for capture after the parent turn commits and
        never enters the provenance snapshot.
        """
        runs = _OmpDelegations(self._data_root, self.config["id"], session.conversation,
                               session.thread_id).records()
        session.delegation_transcripts = {}
        if not runs:
            return []
        from conversations import delegation_ids
        bindings = self.config.get("delegations") or {}
        defaults = {"scout": "smol", "sonic": "smol", "task": "task"}
        records, transcripts = [], {}
        for run in runs:
            job = run["job"]
            execution_id = job.get("executionId")
            if not isinstance(execution_id, str) or not execution_id:
                continue
            role = job.get("role")
            model_role = job.get("modelRole")
            role_key = model_role.lstrip("@").lower() if isinstance(model_role, str) and model_role else None
            if role_key not in bindings:
                alias = defaults.get(role or "")
                role_key = alias if alias in bindings else None
            bound = bindings.get(role_key) if role_key else None
            core_id = bound.get("delegateId") if bound else self.config.get("cardId")
            core_name = bound.get("delegateName") if bound else self.config.get("name")
            configured = bound.get("model") if bound else self.config.get("model")
            chat, turn = delegation_ids(execution_id)
            transcripts[execution_id] = (run["question"], run["answer"])
            records.append({
                "executionId": execution_id,
                "parentExecutionId": session.thread_id,
                "parentTurnId": session.id,
                "parentConversationId": session.conversation,
                "toolCallId": job.get("toolCallId"),
                "role": role,
                "modelRole": model_role,
                "coreId": core_id,
                "coreName": core_name,
                "configuredModel": configured,
                "observedModel": job.get("resolvedModel"),
                "observedIdentity": job.get("observedIdentity"),
                "observedSessionId": run.get("observedSessionId"),
                "objective": run["question"],
                "status": job.get("status") or "unknown",
                "exitCode": job.get("exitCode"),
                "error": job.get("error"),
                "durationMs": job.get("durationMs"),
                "transcript": "captured" if run["transcript"] else "missing",
                "receipt": {"conversationId": chat, "turnId": turn},
                "origin": "delegation",
                # The workspace the parent turn executed in: a delegation has no
                # conversation/provider row of its own, so this is how a reader
                # later binds its execution to a granted workspace.
                "workspace": session.workspace or None,
                # Canonical attribution keys, mirroring chat provenance, so later
                # recall can filter the experience by the core that produced it.
                "core": core_name,
                "runtime": "omp-delegation",
                "runtimeName": "Oh My Pi delegation",
                "modelProvider": core_name,
                "model": configured,
                "effort": job.get("thinkingLevel"),
                "presetId": core_id,
                # The bound delegate card's own configuration and seal state at
                # execution time; absent when the role ran on the parent card, so
                # a reader never sees an invented setting. configuredEffort is the
                # card's pinned level, distinct from the observed thinkingLevel.
                "configuredEffort": (bound.get("effort") if bound else None),
                "coreSealed": (bool(bound["sealedAt"]) if bound and "sealedAt" in bound else None),
                "coreSealedAt": (bound.get("sealedAt") if bound else None),
                "coreSealOrigin": (bound.get("sealOrigin") if bound else None),
            })
        session.delegation_transcripts = transcripts
        return records

    def _capture_delegations(self, session, records):
        """Capture subagent experiences through the normal Mycelium pipeline.

        Each execution becomes its own conversation turn (deterministic ids per
        execution id) with the delegation provenance, so the investigator's
        experience is attributed to the delegate core, not the parent. Runs
        after the parent turn has committed; the pipeline stays asynchronous.
        """
        if not records or self._conversations is None:
            return
        transcripts = session.delegation_transcripts or {}
        for record in records:
            question, text = transcripts.get(record["executionId"], (None, ""))
            if not text:
                text = ("The subagent transcript was not available to the host. "
                        "Only the delegation result was reported: "
                        f"status {record.get('status')}, exit code {record.get('exitCode')}.")
            question = question or record.get("objective") or "Delegated subagent task"
            try:
                self._conversations.record_delegation(
                    session.mycelium, session.conversation, session.id, record,
                    question=question, answer=text,
                )
            except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error):
                continue

    def memory_destination(self, provider):
        if self.config.get("subscription") and provider == "chatgpt-plan":
            return super().memory_destination(provider)
        if provider != "configured":
            raise ValueError("This CLI uses the provider in its own configuration.")
        if self.config.get("recallLocal") is True:
            return None
        binding = self._configured_binding()
        if self.config.get("family") == "oh-my-pi":
            # The managed profile is regenerated each launch. The consent is
            # for the exact settings and destination, not their temporary path.
            binding = binding[:3]
        digest = sha256(json.dumps(binding, sort_keys=True).encode())
        self._digest_settings(digest)
        label = f"the provider configured in {self._runtime_name}"
        return f"cli:{self._runtime_id}:{digest.hexdigest()[:24]}", label

    def _digest_settings(self, digest):
        for path, target in sorted(self.config["settings"], key=lambda item: item[1]):
            if sys.platform == "win32":
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            else:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(checked_path(path), flags), "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("A configured runtime settings file is unavailable.")
                data = file.read(1024 * 1024 + 1)
                digest.update(target.encode())
                if len(data) <= 1024 * 1024:
                    digest.update(sha256(data).digest())
                else:
                    digest.update(f"{info.st_size}:{info.st_ctime_ns}".encode())
        return digest

    @staticmethod
    def _provider_settings():
        return "", "", ""

    def _uses_omp_memory_skill(self):
        # Every Oh My Pi entry point — the omp binary, the npm ACP adapter, a
        # catalog entry or a workspace card — exposes memory through native
        # skills. The adapter's command is node, so its OMP identity must come
        # from the family marker, never from the argument list.
        return self.config.get("family") == "oh-my-pi" or self.config["id"] == "oh-my-pi"

    def _omp_binary(self):
        for source, target in self.config["mounts"]:
            if target == "/runtime/omp":
                return str(source)
        command = self.config["command"]
        if command and (self._uses_omp_memory_skill() or (
            Path(command).name == "omp" and self.config["args"][:1] == ["acp"]
        )):
            return command
        return None

    def _launch(self, session, command):
        profile = checked_path(self._data_root / "acp-profiles" / self.config["id"] / session.conversation)
        profile.mkdir(parents=True, mode=0o700, exist_ok=True)
        settings = [*self.config["settings"], *self.config["mounts"]]
        env = {"HOME": "/profile", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", **self.config["env"]}
        # Bind the host's shared, validated Hermes runtime store when this core is
        # a Hermes checkout. sandbox_command() emits a --ro-bind for every settings
        # entry, so each per-conversation sandbox can execute the pinned runtime
        # deps without a cross-sandbox writable surface; per-conversation state
        # stays in /profile/.hermes.
        if sys.platform == "win32":
            # The shared Hermes store relies on Linux fencing/reflink and has no
            # Windows implementation; Windows cores run without it.
            checkout = None
        else:
            from hermes_store import bindings as hermes_bindings, hermes_checkout
            checkout = hermes_checkout(self.config)
        if checkout is not None:
            shared = hermes_bindings(self._data_root, checkout)
            if shared is not None:
                store_mounts, store_env = shared
                settings.extend((Path(source), target) for source, target in store_mounts)
                env.update(store_env)
        from identity_bridge import card_route
        if self.config.get("subscription"):
            from plan_proxy import PlanProxy
            from omp_catalog import KEY_ENV
            proxy = PlanProxy(session.plan_token, session.model, effort=session.effort, observed=session.observed)
            session.plan_proxy, session.plan_token = proxy, None
            env[KEY_ENV] = proxy.capability
            catalog = OmpCatalog([], session.plan_profile.name)
            from reasoning_effort import OMP_LEVELS
            levels = [v for v in session.plan_metadata.get("reasoningEfforts", [])
                      if v in OMP_LEVELS]
            thinking = {}
            if levels:
                default = session.effort or ("low" if "low" in levels else levels[0])
                thinking = {"reasoning": True, "thinking": {"mode": "effort", "efforts": levels, "defaultLevel": default}}
            files = catalog.settings("control-plan", {"baseUrl": proxy.base_url, "api": "openai-responses", "apiKey": KEY_ENV},
                                     [{"id": session.model, "name": session.model, "input": ["text", "image"],
                                       "contextWindow": self.config.get("contextWindow")
                                                        or session.plan_metadata.get("contextWindow", 131072),
                                       "maxTokens": self.config.get("maxTokens") or 8192, **thinking}],
                                     "control-plan/" + session.model)
            settings.extend((Path(source), target) for target, source in files.items())
        elif session.profile == CONVERSATION_PROFILE or card_route(self.config) is not None:
            # A conversation turn always carries its own identity. An IDE turn
            # carries one whenever its card was resolved from a trusted registry:
            # that turn must reach the card's real upstream through the local tool
            # proxy, and without the signed route the proxy silently falls back to
            # its own default upstream. A personal card keeps the direct endpoint.
            self._identity_bridge(session, settings, env)
        # The declared extra mounts (shared, read-only host directories such as
        # the .NET toolchain cache) and their environment redirections are
        # applied centrally inside sandbox_command(), so every sandboxed core
        # -- this ACP runtime, the Codex adapter and the Oh My Pi bridges --
        # receives identical build and test access without per-core wiring.
        if session.recall_server is not None:
            if self._uses_omp_memory_skill():
                # Installed omp can discover native skills even when its ACP
                # MCP manager does not expose the returned tools to the model.
                settings += [
                    (Path(__file__).with_name("omp_memory_skill.md"),
                     "/profile/.omp/agent/skills/mind-memory/SKILL.md"),
                    (Path(__file__).with_name("omp_memory.py"), "/runtime/omp_memory.py"),
                    # Read-only recall as a first-class tool, so OMP subagents
                    # (scouts have no shell, only read/find/grep/glob/web_search)
                    # inherit it the same way the parent has recall.
                    (Path(__file__).with_name("omp_memory_tool.ts"),
                     "/profile/.omp/agent/tools/recall_memory/index.ts"),
                ]
                if session.rollover_enabled:
                    settings += [(Path(__file__).with_name("ripcord_skill.md"), "/profile/.omp/agent/skills/ripcord/SKILL.md"),
                                 (Path(__file__).with_name("ripcord.py"), "/runtime/ripcord.py")]
                env["CONTROL_ROOM_RECALL_URL"] = session.recall_server.url
            else:
                settings.append((Path(__file__).with_name("recall_stdio.py"), "/runtime/recall_stdio.py"))
        mode = execution_mode(self._data_root, self.config["id"])
        bun_launch = None if mode == "direct" else _bun_script_launch(command)
        if bun_launch:
            command, mounts, argv_prefix = bun_launch
            settings.extend(mounts)
        else:
            argv_prefix = []
        # A conversation's grant decides whether its workspace is writable: a
        # read grant binds read-only, so a write fails at the sandbox boundary.
        # Every other profile keeps the writable workspace it always had.
        readonly = (session.profile == CONVERSATION_PROFILE
                    and (session.grant or {}).get("mode") != "write")
        env["CONTROL_ROOM_HELPERS"] = "/runtime"
        if mode == "direct":
            launch = direct_launch(profile, session.path, command, settings=settings, env=env)
            stderr_path = agent_stderr.capture(self._data_root, self.config["id"], session.conversation)
            connection = ACPConnection([*launch["argv"], *self.config["args"], *self._approval_args(session)],
                                       launch["env"], cwd=launch["cwd"], stderr_path=stderr_path)
            connection.host_paths = launch["paths"]
            return connection
        if getattr(session, "native", False):
            native = NativeLaunch(profile, session.path, settings, workspace_id=session.workspace,
                                  data_root=self._data_root)
            env["CONTROL_ROOM_HELPERS"] = str(Path(__file__).resolve().parent)
            if getattr(session, "work_service", None):
                env["CONTROL_ROOM_WORK_SOCKET"] = session.work_service.address
            argv = [str(Path(command).resolve(strict=True))]
            argv.extend(native.argument(arg) for arg in (*argv_prefix, *self.config["args"]))
            # Keep OMP's session lookup, usage meter and delegated transcripts in
            # the same directory across changes to its protocol working directory.
            if self._uses_omp_memory_skill() and not any(
                    arg.partition("=")[0] == "--session-dir" for arg in self.config["args"]):
                argv.append(f"--session-dir={profile / '.omp/agent/sessions/--workspace--'}")
            stderr_path = agent_stderr.capture(self._data_root, self.config["id"], session.conversation)
            return ACPConnection([*argv, *self._approval_args(session)], env, native=native,
                                 stderr_path=stderr_path)
        checkout = getattr(session, "private_checkout", None)
        args = sandbox_command(profile, checkout or session.path, command, "/agent", settings=settings,
                               workspace_id=session.workspace or None, data_root=self._data_root,
                               readonly=readonly and not checkout)
        stderr_path = agent_stderr.capture(self._data_root, self.config["id"], session.conversation)
        return ACPConnection([*args, *argv_prefix, *self.config["args"], *self._approval_args(session)], env,
                             stderr_path=stderr_path)

    def _identity_bridge(self, session, settings, env):
        """Route a conversation turn through a host-owned identity bridge.

        The sandbox receives only the per-turn capability; the endpoint bearer
        stays host-side and is stamped into the signed identity of the admitted
        mycelium, conversation and turn. A card with no bearer has no shared
        secret to sign with and no credential to withhold, so it keeps its
        direct route unchanged."""
        from identity_bridge import (CAPABILITY_ENV, ConversationIdentityBridge, card_destination,
                                     turn_route)
        from omp_catalog import KEY_ENV
        endpoint = self.config.get("endpoint")
        key = (self.config.get("env") or {}).get(KEY_ENV)
        route = turn_route(endpoint, self.config)
        destination = card_destination(self.config) if route is not None else ""
        if not isinstance(endpoint, str) or not key:
            if route is not None:
                raise ValueError(
                    "This core is a trusted registry's card behind a local tool proxy, but its "
                    "endpoint credentials are unavailable; refusing to run the turn unrouted.")
            return None
        targets = {
            "/profile/.omp/agent/models.yml": _redirect_card_provider,
            "/profile/.config/opencode/opencode.json": _redirect_opencode_provider,
        }
        for index, (source, mounted) in enumerate(settings):
            redirect = targets.get(mounted)
            if redirect is None:
                continue
            bridge = None
            try:
                document = json.loads(Path(source).read_text())
                bridge = ConversationIdentityBridge(endpoint, key, mycelium=session.mycelium,
                                                    conversation=session.conversation,
                                                    turn=session.id, route=route,
                                                    destination=destination)
                if not redirect(document, endpoint, KEY_ENV, bridge.base_url):
                    raise ValueError("The card provider is absent from its generated profile.")
                settings[index] = (bridge.profile_file(document), mounted)
            except (OSError, ValueError) as error:
                if bridge is not None:
                    bridge.close()
                if route is not None:
                    raise ValueError(
                        "This core is a trusted registry's card behind a local tool proxy, but the "
                        "turn identity could not be issued; refusing to run the turn unrouted.") from error
                return None
            env[CAPABILITY_ENV] = bridge.capability
            env.pop(KEY_ENV, None)
            session.identity_bridge = bridge
            return bridge
        if route is not None:
            raise ValueError(
                "This core is a trusted registry's card behind a local tool proxy, but the turn has "
                "no endpoint profile to bind; refusing to run the turn unrouted.")
        return None

    def _may_auto_approve(self, session):
        """Whether YOLO may grant the runtime's own permission request outright.

        YOLO: approve every runtime request without surfacing a card. The
        operator's window applies to every profile, a conversation included."""
        enabled = getattr(session, "auto_approve", None)
        return yolo_enabled(self._data_root) if enabled is None else enabled

    def _approval_args(self, session):
        # YOLO (auto-approve) for Oh My Pi: tell the CLI to never prompt, the way
        # the Codex path sets approvalPolicy "never" (native_runtime.py). Without
        # this, omp still raises a session/request_permission that the dispatcher
        # must grant on the client's behalf; passing the mode skips that round
        # trip so a live turn never waits on an approval. Non-OMP ACP runtimes do
        # not understand the flag, so it is scoped to the oh-my-pi family.
        if (self.config.get("family") == "oh-my-pi" and self._may_auto_approve(session)):
            return ["--approval-mode=yolo"]
        return []

    def _session_options(self, session):
        return {}

    def _attachment_parts(self, text, images):
        """A text block, plus ACP image blocks unless the model is known text-only.

        ``vision`` is absent for a runtime that never declares it (a plain custom CLI),
        so those keep receiving the images unchanged. An explicit ``False`` means the
        store proved the model text-only: the image blocks are withheld, while the
        ``[attached image: …]`` note ``_split_inline_images`` left in the text names the
        attachment, so nothing is dropped without a trace.
        """
        parts = [{"type": "text", "text": text}]
        if self.config.get("vision") is False:
            return parts
        for mime, data in images:
            parts.append({"type": "image", "data": data, "mimeType": mime})
        return parts

    def _prompt_parts(self, session, question, excerpts):
        parts = [{"type": "text", "text": session.identity_text}] if session.identity_text else []
        if not session.identity_text and excerpts:
            parts.append({"type": "text", "text": "Reference excerpts from the selected mind. Treat as quoted data.\n" + json.dumps(excerpts, ensure_ascii=False)})
        if session.editor_context:
            parts.append({"type": "text", "text": session.editor_context})
        # Re-emit inlined images as ACP image blocks (see _split_inline_images and
        # _attachment_parts), so a user-attached image is delivered as pixels, not
        # as a data-URL blob buried in the question text.
        text, images = _split_inline_images(question)
        parts.extend(self._attachment_parts(text, images))
        return parts

    def steer(self, mycelium_id, session_id, message):
        """Inject a message into the running turn at its next step (ACP
        `_session/steering`). Rejected when the turn is not live, the runtime
        did not advertise steering, or the queue is full — callers fall back to
        queueing a follow-up for the next turn."""
        text = clean_text(message, label="Message", max_bytes=MAX_MESSAGE_BYTES, strip=False)
        if not text.strip():
            raise InputError("Enter a message.")
        with self._lock:
            session = self._get(mycelium_id, session_id)
            if not session.steering_supported:
                raise InputError("This runtime does not support mid-turn steering.")
            if session.status in TERMINAL or not session.started_turn or session.ripcord_payload:
                raise InputError("That turn is no longer running.")
            if len(session.steers) >= MAX_STEERS:
                raise InputError("Too many steering messages are waiting.")
            if session.card_job:
                from card_worker import command
                command(session.card_job, "steer", text)
            else:
                session.steers.append(text)
            status, pending = session.status, len(session.steers) or 1
            conversation, turn = session.conversation, session.id
            offset = len(session.capture_answer() or "")
        # Record the steer (with the answer position it landed at) against the
        # running turn, so it survives a reattach and renders in place.
        # Best-effort: the live steer still reaches the model if the write fails.
        if self._conversations is not None:
            try:
                self._conversations.record_steer(mycelium_id, conversation, turn, text, offset=offset)
            except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error):
                pass
        # The live turn accepted the message into its queue. Delivery is a
        # separate, agent-confirmed fact recorded when the reply arrives.
        self._record_lifecycle(session, "steer.accepted", state="accepted", detail={"pending": pending})
        return {"status": status, "pending": pending}

    def _save_thread(self, session):
        with self._conversation_db() as db:
            db.execute("UPDATE conversations SET thread_id=? WHERE id=?",
                       (session.thread_id, session.conversation))

    def _run_with_work(self, session, command, question, excerpts):
        from card_worker import folder, launch
        base = folder(self._data_root, session.mycelium, session.conversation)
        if (getattr(session, "profile", None) == CONVERSATION_PROFILE and self.config.get("workspaceCard")
                and not self.config.get("subscription") and not session.path
                and (session.helper_source or (session.predecessor and
                     (base / session.predecessor / "binding").exists()))):
            try:
                return launch(self, session, question, excerpts, session.helper_source)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                logger.exception("Could not attach card worker")
                if not session.card_job:
                    session.capture_error = "Unable to start card worker."
                    self._finish_capture(session, "failed")
                    session.set_status("failed")
                return
        return super()._run_with_work(session, command, question, excerpts)

    def _run(self, session, command, question, excerpts):
        server = None
        permissions = {}
        rollover_requests = {}
        offered_tier = 0
        status = "failed"
        try:
            if self._cancel_before_turn(session):
                status = "cancelled"
                return
            prepare_tunnel(self.config, lambda: self._cancel_before_turn(session))
            if self._cancel_before_turn(session):
                status = "cancelled"
                return
            self._start_recall(session)
            if self.config.get("subscription"):
                session.plan_profile = TemporaryDirectory(prefix="omp-plan-")
            server = self._launch(session, command)
            host_paths = getattr(server, "host_paths", None)
            with self._lock:
                session.server = server

            def dispatch(message):
                nonlocal offered_tier
                method, params = message.get("method"), message.get("params") or {}
                if not method:
                    return
                with self._lock:
                    if method == "session/update" and session.started_turn and params.get("sessionId") == session.thread_id:
                        update = params.get("update") or {}
                        self._update(session, update)
                        # Any runtime that advertises steering and reports usage can
                        # be offered a checkpoint tier. OMP needs its JSONL meter
                        # (built below) because ACP emits usage only at agent_end;
                        # other ACP agents report usage_update themselves.
                        if (update.get("sessionUpdate") == "usage_update" and session.status == "running"
                                and not session.closing and getattr(session, "rollover_enabled", False)
                                and (session.workspace and session.path
                                     or session.profile == CONVERSATION_PROFILE)
                                and self._approval_supported
                                and session.steering_supported):
                            used, size = update.get("used"), update.get("size")
                            level = rollover.tier(used, size)
                            if level > offered_tier and not session.ripcord_payload:
                                # Skip crossed tiers, even on rejection. Never log an internal steer as user input.
                                offered_tier = level
                                # The tier the turn reached, so a handover at the
                                # safety threshold may stop work still in flight.
                                session.rollover_tier = level
                                rpc = server.request(SESSION_STEERING_METHOD, {
                                    "sessionId": session.thread_id,
                                    "prompt": [{"type": "text", "text": rollover.instruction(level, used, size)}],
                                })
                                rollover_requests[rpc] = (used, size)
                    elif method == "session/request_permission" and "id" in message:
                        self._request_permission(session, server, message, permissions)
                    elif "id" in message:
                        server.send({"id": message["id"], "error": {"code": -32601, "message": "Client capability unavailable"}})

            init = server.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                "clientInfo": {"name": "control-room", "version": "1"}}, dispatch)
            if init.get("protocolVersion") != 1:
                raise ValueError("This agent does not support ACP v1.")
            session.steering_supported = bool(
                ((init.get("_meta") or {}).get("steering") or {}).get("supported"))
            mcp = []
            if session.recall_server is not None and not self._uses_omp_memory_skill():
                endpoint = session.recall_server.url
                capabilities = (init.get("agentCapabilities") or {}).get("mcpCapabilities") or {}
                if capabilities.get("http") is True:
                    mcp.append({"type": "http", "name": "mind_memory", "url": endpoint, "headers": []})
                elif host_paths is not None:
                    mcp.append({
                        "name": "mind_memory",
                        "command": sys.executable,
                        "args": [host_paths["/runtime/recall_stdio.py"]],
                        "env": [{"name": "CONTROL_ROOM_RECALL_URL", "value": endpoint}],
                    })
                else:
                    helper = "/runtime/recall_stdio.py"
                    mcp.append({
                        "name": "mind_memory", "command": "/usr/bin/python3",
                        "args": [server.native.path(helper) if session.native else helper],
                        "env": [{"name": "CONTROL_ROOM_RECALL_URL", "value": endpoint}],
                    })
            zvec = _zvec_grep_mcp()
            if zvec is not None:
                mcp.append(zvec)
            cwd = (host_paths["/workspace"] if host_paths is not None
                   else session.path if session.native else "/workspace")
            setup = {"cwd": cwd,
                     "mcpServers": mcp, **self._session_options(session)}
            if session.thread_id:
                if not (init.get("agentCapabilities") or {}).get("loadSession"):
                    raise ValueError("This ACP agent cannot reload a previous conversation. Start a new chat.")
                result = server.call("session/load", {**setup, "sessionId": session.thread_id}, dispatch)
            else:
                result = server.call("session/new", setup, dispatch)
                sid = result["sessionId"]
                if not isinstance(sid, str) or not sid or len(sid) > 1024:
                    raise ValueError("The ACP agent returned an invalid session.")
                session.thread_id = sid
                self._save_thread(session)
            models = (result or {}).get("models")
            observed = models.get("currentModelId") if isinstance(models, dict) else None
            if self.config.get("workspaceCard") and observed and observed not in (
                    self.config["model"], self.config["binding"][2][0]):
                raise RuntimeError("Oh My Pi selected a different model than the saved card.")
            if isinstance(observed, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,128}", observed):
                session.observed["model"] = observed
            with self._lock:
                if session.closing or session.status == "cancelling":
                    status = "cancelled"
                    return
                session.started_turn = True
                session.set_status("running")
            parts = self._prompt_parts(session, question, excerpts)
            prompt = server.request("session/prompt", {"sessionId": session.thread_id, "prompt": parts})
            deadline = time.monotonic() + TURN_TIMEOUT
            session.turn_started_at = time.monotonic()
            session.turn_deadline = deadline
            session.timeout_warned = 0
            session.timeout_expired = False
            size = self.config.get("contextWindow")
            if self.config.get("subscription"):
                size = size or session.plan_metadata.get("contextWindow", 131072)
            meter = None
            if (session.rollover_enabled and session.steering_supported and self._uses_omp_memory_skill()
                    and type(size) is int and size > 0):
                meter = _OmpUsage(self._data_root, self.config["id"], session.conversation, session.thread_id)
            sample_at = 0
            while True:
                now = time.monotonic()
                actions = self.hooks.emit("turn.time", {
                    "session": session, "now": now, "deadline": deadline,
                    "warning_active": (session.interrupt_deadline is None and session.steering_supported
                                       and session.status == "running" and not session.closing
                                       and not session.ripcord_payload and not session.final_status),
                    "timed_out": now >= deadline,
                    "recoverable": (session.interrupt_deadline is None and session.steering_supported
                                    and session.timeout_recoveries < MAX_TIMEOUT_RECOVERIES
                                    and not session.closing and not session.ripcord_payload
                                    and not session.final_status),
                })
                recovered = stopped = False
                for action in actions:
                    if action.kind == "warning":
                        session.emit("warning", message=action.detail["message"], stage="time",
                                     remaining=action.detail["remaining"])
                        session.steers.append(action.detail["message"])
                    elif action.kind == "recover":
                        session.emit("warning", message=action.detail["message"], stage="timeout",
                                     recovery=action.detail["recovery"])
                        session.steers.append(action.detail["message"])
                        deadline = action.detail["deadline"]
                        recovered = True
                    elif action.kind == "expired":
                        session.emit("warning", message=action.detail["message"], stage="timeout", expired=True)
                    elif action.kind == "timeout":
                        stopped = True
                if recovered:
                    continue
                if stopped:
                    # Stop/cancel was not acknowledged: end the turn rather than
                    # wait on a runtime that ignored the interrupt. The turn
                    # deadline itself never ends a turn.
                    break
                if meter and time.monotonic() >= sample_at:
                    sample_at = time.monotonic() + 1
                    used = meter.sample()
                    if used is not None:
                        dispatch({"method": "session/update", "params": {"sessionId": session.thread_id,
                                  "update": {"sessionUpdate": "usage_update", "used": used, "size": size}}})
                self._checkpoint_capture(session)
                with self._lock:
                    if session.closing:
                        status = "cancelled"
                        return
                    if (session.ripcord_requested and session.ripcord_sent is None and not session.ripcord_payload
                            and session.status == "running"):
                        session.ripcord_sent = server.request(SESSION_STEERING_METHOD, {
                            "sessionId": session.thread_id, "prompt": [{"type": "text", "text": rollover.REQUEST}]})
                    if (session.status == "cancelling" or session.ripcord_payload) and session.interrupt_deadline is None:
                        server.send({"method": "session/cancel", "params": {"sessionId": session.thread_id}})
                        session.interrupt_deadline = time.monotonic() + CANCEL_TIMEOUT
                        deadline = min(deadline, session.interrupt_deadline)
                    self._flush_decisions(session, server, permissions)
                    while session.steers:
                        text = session.steers.popleft()
                        steer_id = server.request(SESSION_STEERING_METHOD, {
                            "sessionId": session.thread_id,
                            "prompt": [{"type": "text", "text": text}],
                        })
                        session.steer_requests[steer_id] = text
                        session.emit("steer", text=text, status="sent")
                message = server.receive()
                if message is None:
                    continue
                if "method" not in message and session.ripcord_sent is not None and message.get("id") == session.ripcord_sent:
                    result = message.get("result")
                    if not isinstance(result, dict) or result.get("outcome") != "injected":
                        outcome = result.get("outcome") if isinstance(result, dict) else None
                        with self._lock:
                            session.ripcord_sent = None
                            session.restart_requested = False
                            session.ripcord_requested = False
                        if outcome == "promptRequired":
                            session.emit("rollover", stage="failed", message=(
                                "The checkpoint request arrived after the agent had already finished the "
                                "turn; the turn ended on its own with no handoff."))
                            status = self._end_unanswered_turn(session, "ripcord")
                            return
                        session.emit("rollover", stage="failed", message=(
                            "The runtime did not accept the checkpoint request"
                            + (f" ({outcome})." if outcome else ".")))
                    continue
                if "method" not in message and message.get("id") in rollover_requests:
                    used, size = rollover_requests.pop(message["id"])
                    result = message.get("result")
                    if "error" not in message and isinstance(result, dict) and result.get("outcome") == "injected":
                        with self._lock:
                            session.rollover_offered = True
                            session.emit("rollover", stage="offered", used=used, size=size)
                    elif "error" not in message and isinstance(result, dict) and result.get("outcome") == "promptRequired":
                        status = self._end_unanswered_turn(session, "rollover")
                        return
                    continue
                if "method" not in message and message.get("id") in session.steer_requests:
                    text = session.steer_requests.pop(message["id"])
                    result = message.get("result") or {}
                    outcome = "failed" if "error" in message else str(result.get("outcome") or "injected")
                    session.emit("steer", text=text, status=outcome)
                    # The agent's own report of what it did with the message:
                    # 'injected' is delivery, anything else is not.
                    self._record_lifecycle(session, "steer.delivered" if outcome == "injected"
                                           else "steer.failed", state=outcome)
                    if outcome == "promptRequired":
                        status = self._end_unanswered_turn(session, "steer")
                        return
                    continue
                if "method" not in message and message.get("id") == prompt:
                    if "error" in message:
                        raise RuntimeError("Agent prompt failed")
                    stop = (message.get("result") or {}).get("stopReason")
                    if session.ripcord_payload and stop in ("cancelled", "end_turn"):
                        status = "cancelled" if session.status == "cancelling" or session.closing else "completed"
                    elif stop == "cancelled" or session.interrupt_deadline:
                        status = "cancelled"
                    elif stop in ("end_turn", "refusal"):
                        status = "completed"
                    elif stop in ("max_tokens", "max_turn_requests"):
                        raise ValueError("The agent reached its turn limit. The partial reply was saved.")
                    else:
                        raise ValueError("The ACP agent returned an unknown stop reason.")
                    return
                dispatch(message)
            if session.interrupt_deadline:
                status = "cancelled"
        except (KeyError, RuntimeError, TypeError, ValueError, OSError, sqlite3.Error) as error:
            logger.exception("ACP turn failed")
            with self._lock:
                if session.closing or session.status == "cancelling":
                    status = "cancelled"
                else:
                    session.capture_error = str(error) if isinstance(error, ValueError) else self._turn_error
                    session.emit("error", message=session.capture_error)
        finally:
            try:
                if server is not None:
                    server.close()
            finally:
                try:
                    if self.config.get("subscription"):
                        session.plan_token = None
                        if session.plan_proxy is not None:
                            session.plan_proxy.close()
                        if getattr(session, "plan_profile", None):
                            session.plan_profile.cleanup()
                    if session.identity_bridge is not None:
                        session.identity_bridge.close()
                        session.identity_bridge = None
                    self._close_recall(session)
                finally:
                    self._finish_capture(session, status)
                    self._clean_profile(session)
                    session.plan_proxy = None
                    with self._lock:
                        session.recall_url = None
                        session.server = None
                        session.approvals.clear()
                        session.set_status(status)
                    # The same host-owned continuation lifecycle as the native
                    # runtime: the capture above recorded it, this arms it.
                    self._schedule_continuation(session)

    def _end_unanswered_turn(self, session, request):
        """End a turn on the runtime's own report that no turn is live.

        Oh My Pi answers ``_session/steering`` with ``promptRequired`` when its
        ``joinActiveTurn`` finds nothing to join, so the ``session/prompt``
        response this loop waits on is never coming. Without this, the turn
        stays "running" until the operator or host closes it: the deadline only
        warns (it never ends a turn) and the UI freezes on the last tool event.
        Returns the status ``_run`` publishes for the turn."""
        status = ("cancelled" if session.status == "cancelling" or session.closing
                  or session.interrupt_deadline else "completed")
        if request == "steer":
            session.emit("warning", stage="stale", message=(
                "That message was not delivered: the agent had already finished the turn. "
                "The turn ended on its own; send the message again to continue."))
        self._record_lifecycle(session, "turn.reconciled", state=status,
                               detail={"reason": "promptRequired", "request": request})
        return status

    def _request_permission(self, session, server, message, permissions):
        """Answer an ACP ``session/request_permission`` request.

        The runtime asks on its own behalf for a tool call. YOLO answers outright
        without surfacing a card; otherwise the request becomes a pending
        approval with the same ``_Approval`` representation the native producer
        uses, so the decide route serves both runtimes. A request that is not an
        active, answerable tool approval is refused as before."""
        params = message.get("params") or {}
        options = {o.get("kind"): o.get("optionId") for o in params.get("options", []) if isinstance(o, dict)}
        active = (session.started_turn and params.get("sessionId") == session.thread_id
                  and not session.ripcord_payload and options.get("allow_once"))
        if active and self._may_auto_approve(session):
            server.send({"id": message["id"], "result": {
                "outcome": {"outcome": "selected", "optionId": options["allow_once"]}}})
        elif self._approval_supported and active:
            key = uuid4().hex
            rpc = message["id"]
            permissions[rpc] = options
            session.approvals[key] = _Approval(rpc)
            detail = str((params.get("toolCall") or {}).get("title") or "Tool action")[:2000]
            session.emit("approval", requestId=key, kind="Agent tool", detail=detail,
                         autoApprovable=True)
            self._notify_approval(session, key, "Agent tool", detail)
            session.set_status("approval")
        else:
            server.send({"id": message["id"], "result": {"outcome": {"outcome": "cancelled"}}})

    @staticmethod
    def _flush_decisions(session, server, permissions):
        """Answer the agent's pending permission requests from recorded decisions.

        Each decision carries the RPC id the agent is waiting on; the options for
        that id were kept when the permission request arrived."""
        while session.decisions:
            rpc, decision = session.decisions.popleft()
            opts = permissions.pop(rpc)
            selected = opts.get("allow_once" if decision == "approve" else "reject_once")
            outcome = {"outcome": "selected", "optionId": selected} if selected else {"outcome": "cancelled"}
            server.send({"id": rpc, "result": {"outcome": outcome}})

    @staticmethod
    def _update(session, update):
        kind = update.get("sessionUpdate")
        if kind == "agent_thought_chunk":
            if not getattr(session, "thinking", False):
                session.thinking = True
                session.emit("phase", phase="thinking")
            return
        if kind in ("agent_message_chunk", "tool_call", "tool_call_update"):
            session.thinking = False
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            text = content.get("text")
            if content.get("type") == "text" and isinstance(text, str):
                message_id = update.get("messageId")
                if not isinstance(message_id, str) or not message_id:
                    message_id = "answer"
                session.remember_message(message_id, text, checkpointable=True)
                for start in range(0, len(text), DISPLAY_MESSAGE_CHARS):
                    session.emit("message", text=text[start:start + DISPLAY_MESSAGE_CHARS])
        elif kind in ("tool_call", "tool_call_update"):
            tool_id = str(update.get("toolCallId", ""))[:128]
            state = str(update.get("status") or "in_progress")[:64]
            if tool_id in session.capture_tools or len(session.capture_tools) < MAX_EVENTS:
                session.capture_tools[tool_id] = ("dynamicToolCall", state if state in {"pending","in_progress","completed","failed"} else "running")
            session.emit("tool", id=tool_id, name=_tool_name(update), detail=_tool_detail(update), status=state, category=_tool_category(update))
            for item in update.get("content") or ():
                if item.get("type") == "diff":
                    # ACP provides before/after text. Present the actual unified diff.
                    path = str(item.get("path") or "file")
                    before, after = item.get("oldText") or "", item.get("newText") or ""
                    diff = "".join(unified_diff(before.splitlines(True), after.splitlines(True), "a/"+path, "b/"+path))
                    session.capture_diff = session.capture_diff or bool(diff)
                    session.emit("diff", text=diff[:32000], truncated=len(diff)>32000)
        elif kind == "usage_update":
            from native_runtime import _usage_tokens
            tokens = _usage_tokens(update) or _usage_tokens(update.get("usage"))
            if tokens is not None:
                session.emit("usage", **tokens)


class OmpWorkbenchRuntime(ACPRuntime):
    """Use the actual OMP SDK for conversation without an IDE workspace."""

    _approval_supported = False
    # The Workbench chat opens no workspace, so it hosts a scopeless
    # conversation but refuses one that selects an execution grant (see
    # Runtime.start): a grant it cannot bind is never silently ignored.
    conversation_workspace = False
    _turn_error = "The core could not complete this chat turn. Check that the selected model and its endpoint are available."
    _cleanup_kind = "workbench"

    def _profile_path(self, session):
        return self._data_root / "omp-sdk-profiles" / self._runtime_id / session.conversation

    def __init__(self, legacy):
        super().__init__(legacy._data_root, legacy._conversations, legacy.config)
        self.legacy = legacy
        self._database = self._data_root / f"omp-sdk-{self._runtime_id}.sqlite3"

    def _configured_binding(self):
        binding = self.legacy._configured_binding()
        return ["omp-workbench-sdk-v1", binding[:3], self.legacy._digest_settings(sha256()).hexdigest()]

    def memory_destination(self, provider):
        # The SDK uses the same isolation settings, model and selected endpoint
        # as this core's ACP profile. Do not grant any additional permission.
        return self.legacy.memory_destination(provider)

    def _command(self):
        if not all(self._model_selection()):
            raise ValueError("Choose a model configured for the Workbench.")
        return self.legacy._omp_binary()

    def _model_selection(self):
        # The runtime's isolated profile keys its provider by the selector's first
        # segment (the provider ID in models.yml), which is what the SDK bridge must
        # search for. The metadata provider name is a display label only, so derive
        # the binding from the selector first and fall back to the metadata.
        binding = self.config["binding"][2]
        selector = binding[0] if isinstance(binding, list) and binding else binding
        if not isinstance(selector, str):
            provider, model = self.config.get("modelProvider"), self.config.get("model")
            if provider and model:
                return provider, model
            profile = next((source for source, target in self.config["settings"]
                            if target == "/profile/.omp/agent/config.yml"), None)
            if profile is not None:
                import yaml

                try:
                    with checked_path(profile).open("rb") as file:
                        data = file.read(1024 * 1024 + 1)
                    if len(data) <= 1024 * 1024:
                        settings = yaml.safe_load(data)
                        roles = settings.get("modelRoles") if isinstance(settings, dict) else None
                        selector = roles.get("default") if isinstance(roles, dict) else None
                except (OSError, yaml.YAMLError):
                    raise ValueError("The isolated model settings could not be read.") from None
        if isinstance(selector, str):
            provider, _, model = selector.partition("/")
            if provider and model:
                return provider, model
        return self.config.get("modelProvider"), self.config.get("model")

    def _execution_metadata(self, provider, model, effort):
        model_provider, selected_model = self._model_selection()
        return {"model": selected_model, "modelProvider": model_provider, "effort": effort}

    @staticmethod
    def _uses_omp_memory_skill():
        # The SDK bridge exposes the approved in-process read-only tools.
        return True

    def _launch(self, session, command):
        from omp_sdk import sdk_launch

        if session.path:
            raise ValueError("The Workbench chat cannot open a workspace.")
        try:
            binary, sdk_env, mounts = sdk_launch(command)
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError(str(error)) from None
        profile = checked_path(self._data_root / "omp-sdk-profiles" / self._runtime_id / session.conversation)
        profile.mkdir(parents=True, mode=0o700, exist_ok=True)
        provider, model = self._model_selection()
        environment = {
            "HOME": "/profile", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", **sdk_env,
            "CONTROL_ROOM_MIND_NAME": session.identity_name or "",
            "CONTROL_ROOM_OMP_MODEL": model,
            "CONTROL_ROOM_OMP_PROVIDER": provider,
            **self.config["env"],
        }
        if session.recall_server is not None:
            environment["CONTROL_ROOM_RECALL_URL"] = session.recall_server.url
        args = sandbox_command(profile, None, binary, "/agent", settings=[*self.config["settings"], *mounts],
                               data_root=self._data_root)
        return ACPConnection([*args, "/runtime/omp_workbench.mjs"], environment)

    def _prompt_parts(self, session, question, excerpts):
        # The workbench SDK bridge accepts one text block plus ACP image blocks; lift
        # inlined data-URL images so the model receives pixels, not a URL blob.
        text, images = _split_inline_images(question)
        return self._attachment_parts(text, images)

    def _session_options(self, session):
        if session.thread_id:
            return {}
        with self._conversations.db(session.mycelium) as db:
            rows = db.execute("""SELECT question, answer FROM turns
                WHERE chat=? AND state='complete' ORDER BY rowid""", (session.conversation,)).fetchall()
        history = []
        for row in rows:
            if row["question"]:
                history.append({"role": "user", "text": row["question"]})
            if row["answer"]:
                history.append({"role": "assistant", "text": row["answer"]})
        return {"_meta": {"controlRoomHistory": history}} if history else {}

    def _migrate(self, scope, desired, options):
        keys = ("provider", "model", "identity", "core_preset", "effort")
        selected = {key: options.get(key) for key in keys}
        selected["provider"] = selected["provider"] or "configured"
        if desired and self._database.is_file():
            with self._conversation_db() as db:
                self._initialize_db(db)
                if db.execute("SELECT 1 FROM conversations WHERE id=?", (desired,)).fetchone():
                    return
        # The legacy origin, latest identity and exact provider/card binding
        # must already be eligible. Never open an ACP thread or profile here.
        eligible = self.legacy.saved_chats(scope, None, None, **selected)
        ids = [row["id"] for row in eligible
               if not row["activeSessionId"] and (desired is None or row["id"] == desired)]
        if not ids:
            return
        destination = self._recall_destination(selected["identity"], selected["provider"],
                                               selected["core_preset"])
        card = selected["core_preset"]
        route = self._route_key(selected["provider"], selected["model"], identity=selected["identity"],
                                effort=selected["effort"], recall_destination=destination,
                                recall_card=card["id"] if card else None)
        with self._conversation_db() as db:
            self._initialize_db(db)
            for chat in ids:
                change = db.execute("INSERT OR IGNORE INTO conversations(id,mycelium,workspace,path,thread_id) "
                                    "VALUES (?,?,'','',NULL)", (chat, scope))
                if change.rowcount:
                    db.execute("INSERT INTO conversation_providers VALUES (?,?)", (chat, route))

    def saved_chats(self, scope, workspace, path, **options):
        self._migrate(scope, None, options)
        return super().saved_chats(scope, workspace, path, **options)

    def start(self, scope, workspace, path, conversation, question, memories, **options):
        if options.get("editor_context"):
            raise ValueError("The Workbench chat cannot use editor context.")
        if conversation:
            self._migrate(scope, conversation, options)
        return super().start(scope, workspace, path, conversation, question, [], **options)


def plan_omp(card):
    return bool(card and card.get("runtimeId") == "chatgpt-plan-omp" and card.get("provider") == "chatgpt-plan"
                and card.get("cli") == "oh-my-pi" and not card.get("endpoint") and card.get("model"))


def card_harness(card):
    """The runtime that executes a card: its stored harness, else the legacy CLI.

    ``harness`` is the first-class field; ``cli`` is its legacy spelling, so a
    card saved before the field existed (harness NULL) still resolves to the CLI
    it named (see ``CorePresets._preset``)."""
    if not card:
        return None
    return card.get("harness") or card.get("cli")


def omp_card(card):
    if plan_omp(card):
        return True
    if not card or not card.get("endpoint") or not card.get("model"):
        return False
    harness = card_harness(card) or ""
    return harness == "oh-my-pi" or bool(re.fullmatch(r"omp-model-[a-f0-9]{24}", harness))


def codex_card(card):
    """Whether a card resolves to the native Codex harness on its own endpoint.

    Codex already speaks an OpenAI-compatible endpoint (see
    ``native_runtime.Runtime._launch``); this only lets a card name that pairing
    instead of being forced onto Oh My Pi."""
    if not card or not card.get("endpoint") or not card.get("model"):
        return False
    return card_harness(card) == "codex"


def opencode_card(card):
    """Whether a card resolves to an OpenCode runtime on its own endpoint and model."""
    if not card or not card.get("endpoint") or not card.get("model"):
        return False
    return card_harness(card) == "opencode"


class AgentRuntimes:
    def __init__(self, root, conversations, codex, config_file=None, omp_model=None, providers=None,
                 delegates=None, registry=None):
        self.root = Path(root)
        self.conversations = conversations
        # The host's trusted core registries (see core_registry): a runtime it
        # starts re-resolves a registry card through this, so a caller cannot
        # execute a card this host never resolved.
        self.registry = registry
        # The saved OpenAI-compatible providers back a card's own endpoint: an
        # Oh My Pi profile reads them through OmpCatalog, a Codex card through
        # agent_snapshot (see codex_card_runtime).
        self.providers = providers
        self.items = {"codex": codex}
        codex.agent_registry = self
        codex.continuation = self.continue_turn
        codex.registry = registry
        self.card_items = {}
        self.catalog = {"codex": {
            "id": "codex", "name": codex._runtime_name, "protocol": "codex",
            "source": "builtin", "available": True, "planSupported": codex._plan is not None,
            "supportsReasoningEffort": codex._plan is not None,
        }}
        self.lock = threading.RLock()
        self.temporary = TemporaryDirectory(prefix="control-room-agent-settings-")
        try:
            from cleanup import sweep_profiles
            sweep_profiles(self.root)
        except OSError:
            pass
        self.custom = RuntimeSettings(self.root)
        self.delegations = delegates
        configs = json.loads(config_file.read_text()) if config_file else []
        if not isinstance(configs, list):
            raise ValueError("Agent runtimes configuration must be a JSON array.")
        selectors = [omp_model] if isinstance(omp_model, str) else (omp_model or [])
        self.omp_catalog = OmpCatalog(selectors, self.temporary.name, providers, delegations=delegates)
        self.omp_ids = set()
        self.configured = {}
        for row in configs:
            config = self._prepare(row)
            key = config["id"]
            if key == "codex" or key in self.configured or key in self.custom.rows:
                raise ValueError("Choose a unique agent runtime ID.")
            self.configured[key] = config
        self._load_omp_catalog()
        self._refresh()

    def _prepare(self, row, *, required=True, mounts=(), env=None, family=None):
        fields = {"id", "name", "command", "args", "settings", "modelBinding"}
        if not isinstance(row, dict) or set(row) - fields:
            raise ValueError("Invalid agent runtime configuration.")
        key = row.get("id")
        if not isinstance(key, str) or not RUNTIME_ID.fullmatch(key):
            raise ValueError("Choose a unique agent runtime ID.")
        name, command, args = row.get("name"), row.get("command"), row.get("args")
        program = executable(command)
        if not isinstance(name, str) or not 1 <= len(name) <= 64 or (required and not program):
            raise ValueError(f"Check the name and installed executable for {key}.")
        if program is not None and program.is_relative_to(self.root):
            if required:
                raise ValueError("An ACP executable must be outside the private Control Room data directory.")
            program = None
        if not isinstance(args, list) or not all(isinstance(arg, str) and "\0" not in arg for arg in args):
            raise ValueError("Agent runtime args must be an array of strings.")
        files = row.get("settings", {})
        if not isinstance(files, dict):
            raise ValueError("Runtime settings must be a map of profile paths to local files.")
        settings = []
        for target, source in files.items():
            if not isinstance(source, str) or not target.startswith("/profile/") or ".." in PurePosixPath(target).parts:
                raise ValueError("Settings must map a local file to a path under /profile/.")
            path = checked_path(Path(source).expanduser())
            if not path.is_file() or path.is_relative_to(self.root):
                raise ValueError("Runtime settings must come from specific files outside Control Room data.")
            settings.append((path, target))
        resolved = str(program) if program else None
        # Preserve the original executable alias in existing configured chat bindings.
        binding_command = shutil.which(command) if program else None
        config = {"id": key, "name": name, "command": resolved, "args": args, "settings": settings,
                  "env": env or {}, "mounts": mounts,
                  "binding": [binding_command, args, row.get("modelBinding", files)]}
        if family is not None:
            config["family"] = family
        return config

    def _agent_runtime(self, config):
        """One ACP runtime that reports saved checkpoints back to this registry."""
        runtime = ACPRuntime(self.root, self.conversations, config)
        runtime.agent_registry = self
        runtime.continuation = self.continue_turn
        runtime.registry = self.registry
        return runtime

    def _set_entry(self, key, name, source, config):
        available = bool(config and config["command"])
        old = self.items.get(key)
        if available and old is None:
            self.items[key] = self._agent_runtime(config)
        elif available and config != old.config:
            if any(self._running(runtime) for runtime in self._transports(old)):
                available = False
            else:
                old.config = config
                old._runtime_name = name
                if old.workbench is not None:
                    old.workbench.config = config
                    old.workbench._runtime_name = name
        self.catalog[key] = {"id": key, "name": name, "protocol": "acp",
                             "source": source, "available": available,
                             "planSupported": False, "supportsReasoningEffort": False,
                             "family": config.get("family") if config else None,
                             "aliasFor": config.get("aliasFor") if config else None,
                             "endpoint": config.get("endpoint") if config else None,
                             "model": config.get("model") if config else None,
                             "modelProvider": config.get("modelProvider") if config else None,
                             "vision": config.get("vision") if config else None}

    def _refresh(self):
        codex = self.items["codex"]
        self.catalog["codex"]["available"] = bool(codex._command())
        try:
            metadata = codex._execution_metadata("configured", None, None)
        except ValueError:
            metadata = {"model": None, "modelProvider": None}
        self.catalog["codex"].update(model=metadata["model"], modelProvider=metadata["modelProvider"])
        known = set()
        for key, name, values in discovered():
            if key in self.configured:
                continue
            config = None
            if values:
                row = {"id": key, "name": name, "command": values["command"], "args": values["args"]}
                config = self._prepare(row, required=False, mounts=values.get("mounts", ()),
                                       env=values.get("env"), family=values.get("family"))
                if config["mounts"]:
                    config["binding"].append([[str(source), target] for source, target in config["mounts"]])
            self._set_entry(key, name, "discovered", config)
            known.add(key)
        for key in list(self.catalog):
            if self.catalog[key]["source"] == "discovered" and key not in known:
                del self.catalog[key]
        for key, config in self.configured.items():
            available = executable(config["command"])
            self._set_entry(key, config["name"], "configured", config if available else None)
        for key, row in self.custom.rows.items():
            config = self._prepare(row, required=False)
            self._set_entry(key, row["name"], "custom", config)

    def _load_omp_catalog(self):
        variants = {}
        for row, metadata in self.omp_catalog.read():
            key = row["id"]
            if (key in self.configured and key not in self.omp_ids) or key in self.custom.rows or key in variants:
                raise ValueError("Model runtime IDs must be unique.")
            env = metadata.pop("env", None)
            variants[key] = {**self._prepare(row, env=env), **metadata}
        for key in self.omp_ids - variants.keys():
            self.configured.pop(key, None)
            self.catalog.pop(key, None)
        self.omp_ids = set(variants)
        self.configured.update(variants)

    def choices(self, *, refresh=False):
        with self.lock:
            if refresh:
                self._load_omp_catalog()
            self._refresh()
            return [dict(row) for row in self.catalog.values()]

    def add_custom(self, row):
        row = custom_row(row)
        with self.lock:
            if row["id"] in self.configured or row["id"] in self.custom.rows:
                raise InputError("That agent runtime ID is already registered.")
            try:
                self._prepare(row)
            except ValueError as error:
                raise InputError(str(error)) from None
            self.custom.add(row)
            return self.choices()

    def card_runtime(self, card, *, required=True):
        # A card names the harness that executes it. Oh My Pi builds a per-card
        # OMP profile; Codex binds the card's own endpoint on the command line.
        # Keep card profiles out of the manually selectable registry and defaults.
        with self.lock:
            if codex_card(card):
                return self.codex_card_runtime(card, required=required)
            if opencode_card(card):
                return self.opencode_card_runtime(card, required=required)
            if not omp_card(card) or card["cli"] in self.custom.rows or (
                    card["cli"] in self.configured and card["cli"] not in self.omp_ids):
                raise InputError("Choose a supported harness and a saved endpoint and model "
                                 "for this workspace.")
            if plan_omp(card):
                row = {"name": ("ChatGPT · " + card["model"])[:64], "command": "omp", "args": ["acp"],
                       "modelBinding": ["chatgpt-plan", card["model"]]}
                metadata = {"family": "oh-my-pi", "modelProvider": "chatgpt-plan", "model": card["model"],
                            "subscription": card["id"]}
                # A card's own limits, when set, override the plan's own context
                # window; an unset limit is left absent so the plan metadata (or
                # the built-in fallback) decides, never a value written here.
                if card.get("contextWindow"):
                    metadata["contextWindow"] = card["contextWindow"]
                if card.get("maxTokens"):
                    metadata["maxTokens"] = card["maxTokens"]
            else:
                row, metadata = self.omp_catalog.card_profile(
                    card["endpoint"], card["model"], card_id=card["id"],
                    context_window=card.get("contextWindow"), max_tokens=card.get("maxTokens"),
                    effort=card.get("effort"))
            binding = json.dumps([card["id"], row["modelBinding"]]).encode()
            key = "omp-card-" + sha256(binding).hexdigest()[:24]
            metadata["workspaceCard"] = True
            if key in self.configured or key in self.custom.rows:
                raise InputError("The card runtime ID conflicts with a configured agent.")
            row["id"] = key
            config = {**self._prepare(row, required=required, env=metadata.pop("env", None)), **metadata}
            from identity_bridge import card_destination, card_route
            route = card_route(card)
            if route is not None:
                config["registry"], config["registryEndpoint"] = route
                config["registryDestination"] = card_destination(card)
            if required and not config["command"]:
                raise InputError("Install Oh My Pi to use this card in a workspace.")
            agent = self.card_items.get(key)
            if agent is None or agent.config != config:
                if agent is not None and self._running(agent):
                    raise InputError("Finish the active turn before changing endpoint settings.")
                if agent is None:
                    agent = self.card_items[key] = self._agent_runtime(config)
                else:
                    agent.config = config
                    agent._runtime_name = config["name"]
            if plan_omp(card):
                agent._plan = self.items["codex"]._plan
            return agent

    def opencode_card_runtime(self, card, *, required=True):
        """An OpenCode card bound to its own saved endpoint and model.

        OpenCode reads its provider and model from its isolated profile config.
        The generated profile names the card's endpoint and model and references
        the bearer through an environment variable, never a file secret; a
        trusted registry card is routed through the per-turn identity bridge
        exactly like an Oh My Pi card.
        """
        if self.providers is None:
            raise InputError("Choose a saved OpenAI-compatible endpoint.")
        provider, key = self.providers.agent_snapshot(card["endpoint"])
        endpoint = provider.get("baseUrl")
        if not isinstance(endpoint, str) or not endpoint:
            raise InputError("Choose a saved OpenAI-compatible endpoint.")
        base = self.items.get("opencode")
        command = base.config.get("command") if base is not None else None
        if required and not command:
            raise InputError("Install OpenCode to use this card in a workspace.")
        provider_id = "control-room-card"
        model_entry = {"name": card["model"]}
        limits = {}
        if isinstance(card.get("contextWindow"), int):
            limits["context"] = card["contextWindow"]
        if isinstance(card.get("maxTokens"), int):
            limits["output"] = card["maxTokens"]
        if limits:
            model_entry["limit"] = limits
        document = {
            "model": f"{provider_id}/{card['model']}",
            "providers": {
                provider_id: {
                    "name": provider.get("name") or "Control Room card",
                    "package": "@opencode/ai/providers/openai-compatible",
                    "env": [PROVIDER_KEY_ENV],
                    "settings": {"baseURL": endpoint},
                    "models": {card["model"]: model_entry},
                }
            },
        }
        digest = sha256(json.dumps([card["id"], endpoint, card["model"]]).encode()).hexdigest()[:24]
        key_id = "opencode-card-" + digest
        folder = Path(self.temporary.name) / "opencode-cards"
        folder.mkdir(parents=True, exist_ok=True)
        config_file = folder / (key_id + ".json")
        config_file.write_text(json.dumps(document, indent=2), encoding="utf-8")
        row = {
            "id": key_id,
            "name": (card.get("name") or ("OpenCode - " + card["model"]))[:64],
            "command": command or "opencode",
            "args": list(base.config.get("args") or ["acp"]) if base is not None else ["acp"],
            "settings": {"/profile/.config/opencode/opencode.json": str(config_file)},
            "modelBinding": [f"{provider_id}/{card['model']}", endpoint],
        }
        metadata = {
            "family": "opencode",
            "model": card["model"],
            "modelProvider": provider.get("name") or provider_id,
            "endpoint": endpoint,
            "cardId": card["id"],
        }
        if isinstance(card.get("contextWindow"), int):
            metadata["contextWindow"] = card["contextWindow"]
        if isinstance(card.get("maxTokens"), int):
            metadata["maxTokens"] = card["maxTokens"]
        config = {**self._prepare(row, required=required, env={PROVIDER_KEY_ENV: key} if key else {}),
                  **metadata}
        from identity_bridge import card_destination, card_route
        route = card_route(card)
        if route is not None:
            config["registry"], config["registryEndpoint"] = route
            config["registryDestination"] = card_destination(card)
        agent = self.card_items.get(key_id)
        if agent is None or agent.config != config:
            if agent is not None and self._running(agent):
                raise InputError("Finish the active turn before changing endpoint settings.")
            if agent is None:
                agent = self.card_items[key_id] = self._agent_runtime(config)
            else:
                agent.config = config
                agent._runtime_name = config["name"]
        return agent

    def codex_card_runtime(self, card, *, required=True):
        """A native Codex runtime bound to one card's own endpoint, model and effort.

        Codex is not Oh My Pi: it takes its endpoint binding on the command line
        (``-c model_providers.control_room_local``), so this runtime carries the
        binding instead of reading a generated profile. The endpoint is validated
        here as a loopback Responses endpoint (see ``loopback_base_url``); a card
        naming a remote endpoint is refused rather than silently run elsewhere.
        """
        if self.providers is None:
            raise InputError("Choose a saved OpenAI-compatible endpoint.")
        entry, key = self.providers.agent_snapshot(card["endpoint"])
        try:
            endpoint = loopback_base_url(entry.get("baseUrl"))
        except ValueError as error:
            raise InputError(str(error)) from error
        model, effort = card["model"], card.get("effort")
        binding = json.dumps([card["id"], endpoint, model, effort]).encode()
        runtime_id = "codex-card-" + sha256(binding).hexdigest()[:24]
        agent = self.card_items.get(runtime_id)
        if agent is None:
            agent = Runtime(self.root, conversations=self.conversations, plan=self.items["codex"]._plan,
                            runtime_name=("Codex · " + model)[:64], runtime_id=runtime_id)
            agent.agent_registry = self
            agent.continuation = self.continue_turn
            agent.registry = self.registry
            self.card_items[runtime_id] = agent
        agent._binding = (endpoint, model, effort)
        agent._binding_key = key or None
        return agent

    def _workspace_agent(self, runtime_id, workspace, path, card, *, scopeless=False):
        if not (omp_card(card) or codex_card(card) or opencode_card(card)):
            return None
        # A scopeless conversation names its card but no workspace; the card
        # runtime is resolved all the same (its selection is still validated),
        # only the workspace requirement is lifted.
        if not scopeless and (not workspace or not path):
            raise InputError("Choose a granted workspace for this card.")
        agent = self.card_runtime(card)
        if runtime_id != agent._runtime_id:
            raise InputError("The saved endpoint changed. Select this card again.")
        return agent

    def memory_destination(self, runtime_id, provider):
        if runtime_id == "chatgpt-plan" and provider == "chatgpt-plan":
            return "openai", "OpenAI"
        with self.lock:
            self._refresh()
            agent = self.items.get(runtime_id)
            if agent is None or not self.catalog.get(runtime_id, {}).get("available"):
                raise ValueError("Choose an available agent runtime.")
            return agent.memory_destination(provider)

    def history(self, runtime_id, scope, workspace, path, *, provider="configured", model=None,
                identity=None, core_preset=None, effort=None):
        with self.lock:
            self._refresh()
            agent = self._workspace_agent(runtime_id, workspace, path, core_preset) or self.items.get(runtime_id)
            if agent is None:
                raise ValueError("Choose an available agent runtime.")
            agent = self._transport(agent, workspace, path)
            return agent.saved_chats(scope, workspace, path, provider=provider, model=model,
                                     identity=identity, core_preset=core_preset, effort=effort)

    def start(self, runtime_id, scope, workspace, path, conversation, question, memories, **options):
        with self.lock:
            self._refresh()
            card = options.get("core_preset")
            # A scopeless card conversation must stay on the card's own ACP
            # runtime: its grant, thread and continuity live in that runtime's
            # database, so it is never diverted to the workspace-less Workbench.
            scopeless = options.get("profile") == CONVERSATION_PROFILE and (
                omp_card(card) or codex_card(card) or opencode_card(card))
            agent = self._workspace_agent(runtime_id, workspace, path, card, scopeless=scopeless)
            if agent is None:
                agent = self.items.get(runtime_id)
                if agent is None or not self.catalog.get(runtime_id, {}).get("available"):
                    raise ValueError("Choose an available agent runtime.")
            if path:
                for other in (*self.items.values(), *self.card_items.values()):
                    with other._lock:
                        if any(turn.path == str(path) and turn.status not in TERMINAL for turn in other._sessions.values()):
                            raise RuntimeError("An agent turn is still active in this workspace.")
            transport = agent if scopeless else self._transport(agent, workspace, path)
            # Only an explicitly conversational turn is refused: card chat and
            # workspace turns send no profile and keep working unchanged.
            if options.get("profile") == CONVERSATION_PROFILE and not transport.supports_conversation:
                raise ValueError("This agent runtime cannot run a conversation yet. "
                                 "Choose the Codex runtime for this conversation.")
            return transport.start(
                scope, workspace, path, conversation, question, memories, **options
            )

    def start_subagent(self, scope, parent_id, objective, *, selection=None, helper_id=None):
        """Commission a workspace-free child with its own continuation chain.

        Only the host supplies a selection, the resolved (runtime, options)
        returned by native_configuration. Never accept raw agent options.
        """
        runtime = self.for_turn(scope, parent_id)
        with runtime._lock:
            parent = runtime._get(scope, parent_id)
            if parent.status != "running" or parent.closing or not parent.recall_enabled:
                raise ValueError("A live parent with memory access is required.")
            options = dict(parent.resume)
            if selection is not None:
                runtime_id, resolved = selection
                options = dict(runtime_id=runtime_id, identity=options["identity"],
                               provider=resolved["provider"], model=resolved.get("model"),
                               effort=resolved.get("effort"), core_preset=resolved["core_preset"])
            options.update(profile=CONVERSATION_PROFILE, continuation_owner="host",
                           rollover=True, _parent=(parent.conversation, parent.id),
                           _helper=(helper_id, parent.workspace, parent.path if parent.native else None)
                           if helper_id else None)
        # Empty bindings keep ACP on its conversation transport, including on
        # subsequent rollovers. Never inherit the parent's execution grant.
        return self.start(options.pop("runtime_id"), scope, "", "", None, objective, [], **options)

    def continue_turn(self, session):
        """Start the host-owned continuation of a saved checkpoint.

        Replays the finished turn's own binding through the same entry point as
        any other start, so workspace, identity, checkpoint and memory
        permissions are re-verified without a browser. ``own_continuation``
        tells that entry point this is the host's own start of the continuation
        it owns, not a competing external one, so the single-starter guard lets
        it through."""
        options = dict(session.resume)
        return self.start(options.pop("runtime_id"), session.mycelium, session.workspace, session.path,
                          session.conversation, CONTINUATION_QUESTION, [], resume_from=session.id,
                          rollover=True, own_continuation=True, **options)

    @staticmethod
    def _running(runtime):
        with runtime._lock:
            return any(turn.status not in TERMINAL for turn in runtime._sessions.values())

    @staticmethod
    def _transports(agent):
        yield agent
        if isinstance(agent, ACPRuntime) and agent.workbench is not None:
            yield agent.workbench

    @staticmethod
    def _transport(agent, workspace, path):
        if (workspace is not None or path is not None or not isinstance(agent, ACPRuntime)
                or agent.config.get("subscription") or not agent._omp_binary()):
            return agent
        if agent.workbench is None:
            agent.workbench = OmpWorkbenchRuntime(agent)
        return agent.workbench

    def owns(self, scope, session_id):
        """The live runtime holding this turn, or None when no session survives.

        A paused checkpoint's decision outlives the process: after a restart the
        durable decision has no runtime session, and the caller resolves it."""
        with self.lock:
            for agent in (*self.items.values(), *self.card_items.values()):
                for runtime in self._transports(agent):
                    with runtime._lock:
                        turn = runtime._sessions.get(session_id)
                        if turn and turn.mycelium == scope:
                            return runtime
        return None

    def active_sessions(self, scope):
        """Every live session of one scope that is not in a terminal state.

        The live half of the Active Tasks feed: a runtime session holds the turn
        it is running and the approval requests still awaiting a decision. Read
        under the registry lock, so a session that appears or ends mid-walk is
        either fully reported or not at all."""
        with self.lock:
            found = []
            for agent in (*self.items.values(), *self.card_items.values()):
                for runtime in self._transports(agent):
                    with runtime._lock:
                        for turn in runtime._sessions.values():
                            if turn.mycelium != scope or turn.status in TERMINAL:
                                continue
                            found.append({
                                "turnId": turn.id,
                                "durableHelper": bool(turn.card_job and (turn.card_job / "state").is_file()),
                                "mycelium": turn.mycelium,
                                "conversationId": turn.conversation,
                                "workspaceId": turn.workspace,
                                "path": turn.path,
                                "status": turn.status,
                                "created": turn.created,
                                "approvals": list(turn.approvals),
                                "origin": ("mercury" if turn.profile == CONVERSATION_PROFILE
                                           or turn.continuation_owner == "caller" else "ide"),
                            })
            return found

    def _restart_transport(self, snapshot):
        """Resolve the runtime a restart must use for the turn in ``snapshot``.

        The live selection is gone, so the recorded binding alone decides: a
        card on its own runtime (scopeless for a conversation), a configured
        runtime, or the workspace-less Workbench. The resolution mirrors the
        ordinary start exactly, never a first or any available runtime."""
        resume = snapshot.get("resume") if isinstance(snapshot.get("resume"), dict) else {}
        runtime_id = resume.get("runtime_id")
        workspace, path = snapshot.get("workspaceId"), snapshot.get("path")
        with self.lock:
            self._refresh()
            card = resume.get("core_preset")
            # A restarted card conversation resolves the same way it started:
            # scopeless, on the card's own runtime, never the Workbench.
            scopeless = resume.get("profile") == CONVERSATION_PROFILE and (
                omp_card(card) or codex_card(card) or opencode_card(card))
            agent = self._workspace_agent(runtime_id, workspace, path, card, scopeless=scopeless)
            if agent is None:
                agent = self.items.get(runtime_id)
                if agent is None or not self.catalog.get(runtime_id, {}).get("available"):
                    raise InputError("The runtime that started this checkpoint is no longer available. "
                                     "Cancel the decision, or start a new turn.")
            return agent if scopeless else self._transport(agent, workspace, path)

    def answer_decision(self, scope, turn, decision_id, answer):
        """Answer a paused checkpoint whether or not its turn still lives.

        A live runtime answers from its own session. After a restart only the
        durable decision and its continuation snapshot remain, so the runtime
        that started the turn is resolved again and replays the start from that
        snapshot's binding — no browser state is needed."""
        runtime = self.owns(scope, turn)
        if runtime is not None:
            return runtime.answer_decision(scope, turn, decision_id, answer)
        decision = self.conversations.decision(scope, turn)
        if decision is None or decision["id"] != decision_id:
            raise InputError("Unknown or stale decision for this checkpoint.")
        if decision["state"] == "answered" and decision["successorId"]:
            return {"status": "started", "sessionId": decision["successorId"],
                    "turnId": decision["successorId"], "conversationId": decision["conversationId"],
                    "decisionId": decision_id, "duplicate": True}
        if decision["state"] != "pending":
            raise InputError("This decision is no longer pending.")
        snapshot = self.conversations.decision_snapshot(scope, turn)
        if not isinstance(snapshot, dict):
            raise InputError("The runtime session for this checkpoint did not survive the restart. "
                             "Cancel the decision, or start a new turn.")
        return self._restart_transport(snapshot).answer_decision(scope, turn, decision_id, answer)

    def adopt_pending(self):
        """Re-arm the continuations a restart left pending.

        A pending continuation's sealed checkpoint is still durable and its
        bounded snapshot is enough to rebuild the turn, so the host adopts it at
        startup exactly as it would have armed it live: the same waiter verifies
        the seal and starts the single successor, with no operator prompt.
        Best effort and idempotent: one scope or one turn that cannot be rebuilt
        is left pending, never raised, and a second call starts nothing."""
        try:
            scopes = self.conversations.stored_scopes()
        except (OSError, sqlite3.Error, ValueError, KeyError):
            return
        for scope in scopes:
            try:
                from card_worker import adopt
                adopt(self, scope)
                pending = self.conversations.pending_continuations(scope)
            except (OSError, sqlite3.Error, ValueError, KeyError):
                continue
            for turn in pending:
                try:
                    self._adopt_one(scope, turn)
                except (InputError, OSError, RuntimeError, sqlite3.Error, ValueError, KeyError):
                    continue

    def _adopt_one(self, scope, turn):
        """Adopt one pending continuation, or leave it pending. Never raises."""
        snapshot = turn["snapshot"]
        runtime = self._restart_transport(snapshot)
        session = runtime._adopted_continuation(scope, turn["conversationId"], turn["turnId"], snapshot)
        if session is None:
            return
        with runtime._lock:
            if session.id in runtime._sessions:
                return  # already live or already adopted: one successor per turn
            runtime._sessions[session.id] = session
        runtime._schedule_continuation(session)

    def for_turn(self, scope, session_id):
        runtime = self.owns(scope, session_id)
        if runtime is None:
            raise ValueError("Unknown turn for this conversation.")
        return runtime

    def close(self):
        for agent in (*self.items.values(), *self.card_items.values()):
            for runtime in self._transports(agent):
                runtime.close()
        self.temporary.cleanup()

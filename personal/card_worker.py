"""One sandboxed ACP card turn per user unit. Only the host opens Mycelium."""
import json
import logging
import sqlite3
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

from durable_work import publish, unit
from native_runtime import _Session, _Approval, MAX_STEERS

logger = logging.getLogger(__name__)


def folder(root, scope, chat):
    return Path(root) / "card-work" / scope / chat


def read(path):
    return json.loads(path.read_text())


def replace(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    os.replace(tmp, path)


def active(job):
    try:
        result = subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit(job)],
                                timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return True  # A manager outage cannot establish that the worker died.
    return result.returncode not in (3, 4)


def command(job, kind, value):
    if (job / "result").exists():
        raise ValueError("This helper already finished.")
    if kind == "steer" and sum(1 for _ in job.glob("input-*")) >= MAX_STEERS:
        raise ValueError("Too many steering messages are waiting.")
    publish(job / ("input-" + str(time.time_ns()) + "-" + uuid4().hex), [kind, value])


def launch(runtime, session, question, excerpts, source):
    base = folder(runtime._data_root, session.mycelium, session.conversation)
    job = base / session.id
    job.mkdir(mode=0o700, parents=True)
    fields = ("id", "mycelium", "conversation", "workspace", "path", "thread_id", "provider",
              "model", "effort", "identity_text", "identity_name", "editor_context", "profile",
              "rollover_enabled", "rollover_depth", "recall_enabled", "auto_approve",
              "resume", "predecessor", "created")
    state = {key: getattr(session, key) for key in fields}
    # The launch envelope includes provider credentials. Only the anonymous
    # pipe carries it. The reattachment record holds no runtime environment.
    data = json.dumps(dict(config=runtime.config, session=state, question=question,
                           excerpts=excerpts, source=source), default=str).encode() + b"\n"
    publish(job / "binding", {k: v for k, v in state.items() if k != "editor_context"})
    proc = subprocess.Popen(["systemd-run", "--user", "--quiet", "--collect", "--pipe",
                             "--unit=" + unit(job), sys.executable, "-B", str(Path(__file__).resolve()),
                             str(job)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    threading.Thread(target=proc.wait, daemon=True).start()
    with proc.stdin:
        proc.stdin.write(data)
    with runtime._lock:
        session.card_job = job
        if session.status == "cancelling":
            command(job, "cancel", None)
    monitor(runtime, session, job)


def monitor(runtime, s, job):
    from recall_tools import RecallTools
    conv = runtime._conversations
    tools = RecallTools(conv.library, s.mycelium, on_recall=lambda ids, tool:
                        conv.record_recall(s.mycelium, s.conversation, s.id, ids, via=tool))
    check = time.monotonic() + 3
    last = None
    while not s.closing:
        for path in job.glob("query-*"):
            reply = job / path.name.replace("query-", "reply-")
            if not reply.exists():
                try:
                    name, args = read(path)
                    publish(reply, dict(value=tools.call(name, args)))
                except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error):
                    if path.exists():
                        publish(reply, dict(error="Memory lookup unavailable."))
        final = (job / "result").exists()
        path = job / ("result" if final else "state")
        if path.exists() and (final or path.stat().st_mtime_ns != last):
            last = path.stat().st_mtime_ns
            state = read(path)
            with runtime._lock:
                if s.closing:
                    return
                s.started_turn = state["started"]
                s.steering_supported = state["steering"]
                s.thread_id = state["thread"]
                s.observed = state["observed"]
                if final:
                    for key, val in state["capture"].items():
                        setattr(s, key, val)
                    s.capture_tools = {k: tuple(v) for k, v in state["tools"].items()}
                    if state["answer"]:
                        s.remember_message("answer", state["answer"], checkpointable=True)
                        s.emit("message", text=state["answer"])
                    status = state["status"]
                    break
                for key, rpc in state["approvals"].items():
                    if key not in s.approvals and not (job / ("decision-" + key)).exists():
                        s.approvals[key] = _Approval(rpc)
                        s.emit("approval", requestId=key, kind="Agent tool",
                               detail=state["details"].get(key, "Agent tool"), autoApprovable=True)
                if s.status != "cancelling":
                    s.set_status("approval" if s.approvals else state["status"])
        if time.monotonic() >= check:
            check = time.monotonic() + 2
            if not active(job) and not (job / "result").exists():
                status = "failed"
                s.capture_error = "Detached ACP worker stopped without a result."
                break
        time.sleep(.1)
    else:
        return
    if s.closing:
        return
    if s.thread_id:
        runtime._save_thread(s)
    runtime._finish_capture(s, status)
    with runtime._lock:
        s.approvals.clear()
        s.set_status(status)
    runtime._schedule_continuation(s)


def adopt(agents, scope):
    with agents.conversations.db(scope) as db:
        rows = db.execute("SELECT id,chat FROM turns WHERE state='running'").fetchall()
    for row in rows:
        job = folder(agents.root, scope, row["chat"]) / row["id"]
        if not (job / "binding").exists():
            continue
        try:
            state = read(job / "binding")
            if (state["mycelium"], state["conversation"], state["id"]) != (scope, row["chat"], row["id"]):
                raise ValueError("Mismatched worker binding")
            with agents.lock:
                if agents.owns(scope, row["id"]):
                    continue
                runtime = agents._restart_transport(dict(resume=state["resume"], workspaceId="", path=""))
                s = _Session(**state)
                s.card_job = job
                s.worker = threading.Thread(target=monitor, args=(runtime, s, job), daemon=True)
                with runtime._lock:
                    runtime._sessions[s.id] = s
                    s.worker.start()
        except (OSError, KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error):
            # Never replay a commission or prevent other children from attaching.
            logger.exception("Unable to reattach card turn %s", row["id"])


class Memory:
    def __init__(self, job):
        self.job = job

    def call(self, name, arguments):
        token = uuid4().hex
        query = self.job / ("query-" + token)
        reply = self.job / ("reply-" + token)
        publish(query, [name, arguments])
        try:
            for _ in range(500):
                if reply.exists():
                    result = read(reply)
                    if "error" in result:
                        raise ValueError(result["error"])
                    return result["value"]
                time.sleep(.05)
            raise ValueError("Host reconnecting. Retry memory lookup.")
        finally:
            query.unlink(missing_ok=True)
            reply.unlink(missing_ok=True)


def worker(job, envelope):
    from acp_runtime import ACPRuntime
    from recall_tools import TurnRecallServer
    from skills import SkillCatalog

    class Owner(ACPRuntime):
        def _start_recall(self, s):
            if s.recall_enabled:
                s.recall_server = TurnRecallServer(Memory(job),
                    ripcord=(lambda data: self._accept_ripcord(s, data)) if s.rollover_enabled else None,
                    context_status=s.context_status, time_left=s.time_left,
                    skills=SkillCatalog.builtin(rollover=s.rollover_enabled))
                s.recall_url = s.recall_server.url

        def _save_thread(self, s):
            pass  # host commits the binding

        def snapshot(self, s, status):
            return dict(status=status, started=s.started_turn, steering=s.steering_supported,
                        thread=s.thread_id, observed=s.observed,
                        approvals={k: v.rpc_id for k, v in s.approvals.items()},
                        details={e["requestId"]:e["detail"] for e in s.events if e.get("type") == "approval"})

        def _checkpoint_capture(self, s):
            for path in sorted(job.glob("input-*")):
                kind, value = read(path)
                if kind == "steer":
                    s.steers.append(value)
                elif kind == "cancel":
                    s.set_status("cancelling")
                elif kind == "ripcord":
                    s.ripcord_requested = True
                path.rename(job / ("used-" + path.name))
            for key in list(s.approvals):
                decision = job / ("decision-" + key)
                if decision.exists():
                    s.decisions.append((s.approvals.pop(key).rpc_id, read(decision)))
                    if not s.approvals:
                        s.set_status("running")
            state = self.snapshot(s, s.status)
            if state != getattr(self, "last", None):
                replace(job / "state", state)
                self.last = state

        def _finish_capture(self, s, status):
            fields = ("capture_error", "capture_diff", "ripcord_payload", "ripcord_digest",
                      "ripcord_wait", "ripcord_question", "rollover_tier")
            publish(job / "result", dict(self.snapshot(s, status), answer=s.capture_answer(partial=True),
                    tools=s.capture_tools, capture={k: getattr(s, k) for k in fields}))

    s = _Session(**envelope["session"])
    config = envelope["config"]
    for field in ("settings", "mounts"):
        config[field] = [(Path(src), dest) for src, dest in config[field]]
    runtime = Owner(job.parents[3], None, config)
    checkout = job.parent / "checkout"
    try:
        if envelope["source"]:
            from acp_work import clone
            source = Path(envelope["source"])
            if not source.is_dir() or source.resolve() != source:
                raise ValueError("Parent workspace is unavailable.")
            if (source / ".git").exists():
                with (job / "clone.log").open("wb") as log:
                    clone(str(source), checkout, log)
            else:
                # Never walk up to an enclosing repository outside the grant.
                checkout.mkdir(mode=0o700)
        if not checkout.is_dir() or checkout.is_symlink():
            raise ValueError("Missing private checkout.")
    except (OSError, ValueError, subprocess.SubprocessError):
        s.capture_error = "Unable to prepare the helper checkout."
        runtime._finish_capture(s, "failed")
        return
    s.private_checkout = str(checkout)
    runtime._run(s, config["command"], envelope["question"], envelope["excerpts"])


if __name__ == "__main__":
    job = Path(sys.argv[1])
    if publish(job / "started", time.time()):
        worker(job, json.loads(sys.stdin.buffer.readline()))

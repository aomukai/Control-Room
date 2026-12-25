"""Small lifecycle hook seam for runtime policies and their audit trail.

Hooks are plain Python callables registered by point name. A hook may return a
``HookAction`` (or a list of them); the caller executes the action. The bus
keeps a bounded audit deque of every emitted action and hook failure, so a
policy decision can be inspected without adding another log file.
"""

from collections import defaultdict, deque
from dataclasses import dataclass
import os
import threading
import time


def env_seconds(name, default):
    """A positive number of seconds read from ``name``, or ``default``."""
    try:
        value = int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def env_count(name, default):
    """A non-negative count read from ``name``, or ``default``."""
    try:
        value = int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


TIMEOUT_EXTENSION = env_seconds("CONTROL_ROOM_TURN_TIMEOUT_EXTENSION", 30 * 60)
MAX_TIMEOUT_RECOVERIES = env_count("CONTROL_ROOM_TURN_TIMEOUT_RECOVERIES", 2)
TIME_WARNING_SECONDS = env_seconds("CONTROL_ROOM_TURN_WARNING", 15 * 60)
TIME_FINAL_WARNING_SECONDS = env_seconds("CONTROL_ROOM_TURN_FINAL_WARNING", 5 * 60)
TIMEOUT_EXPIRED_NOTICE = (
    "Control Room time notice: this turn has passed its configured time limit and is still "
    "running. Nothing was terminated; the runtime finishes the turn on its own. Press Stop to "
    "end it now."
)
TIMEOUT_WARNING = (
    "Control Room timeout recovery: the previous turn reached the runtime time limit "
    "and timed out. Continue from the work already in progress; do not restart from scratch "
    "or discard existing work. Re-check the workspace and current state, finish the remaining "
    "steps, and report a clear result. If the remaining context cannot finish the task, preserve "
    "a structured checkpoint or handover instead of starting new work."
)


def timeout_warning(session):
    """A recovery steer after the runtime turn timeout; keeps the model on its existing task."""
    text = TIMEOUT_WARNING
    sample = getattr(session, "context_sample", None)
    if sample:
        used, size, _ = sample
        if type(used) is int and type(size) is int and size > 0 and used * 4 >= size * 3:
            text += f" Context is at {used}/{size} tokens ({used * 100 // size}%): wrap up and checkpoint rather than starting new work."
    return text


def time_warning(session, remaining, level):
    """A proactive steer before the runtime turn limit."""
    minutes = "five minutes or less" if level >= 2 else "about fifteen minutes"
    text = (f"Control Room time warning: {minutes} remain in this turn. Finish the current step and "
            "checkpoint or report what remains; do not start new work or a long-running operation.")
    sample = getattr(session, "context_sample", None)
    if sample:
        used, size, _ = sample
        if type(used) is int and type(size) is int and size > 0 and used * 4 >= size * 3:
            text += f" Context is also at {used}/{size} tokens ({used * 100 // size}%): preserve a handover now."
    return text


@dataclass(frozen=True)
class HookAction:
    point: str
    handler: str
    kind: str
    detail: dict


class HookBus:
    MAX_AUDIT = 128

    def __init__(self, max_audit=128):
        self._handlers = defaultdict(list)
        self._audit = deque(maxlen=max_audit)
        self._lock = threading.Lock()

    def on(self, point, name, handler):
        with self._lock:
            self._handlers[point].append((name, handler))

    def emit(self, point, context):
        with self._lock:
            handlers = list(self._handlers.get(point, ()))
        actions = []
        for name, handler in handlers:
            try:
                result = handler(context)
            except (KeyError, TypeError, ValueError, RuntimeError) as error:
                self._record(point, name, "error", {"error": str(error)[:200]})
                continue
            if result is None:
                continue
            results = list(result) if isinstance(result, (list, tuple)) else [result]
            for action in results:
                if isinstance(action, HookAction):
                    actions.append(action)
                    self._record(point, action.handler, action.kind, action.detail)
        return actions

    def _record(self, point, handler, kind, detail):
        safe = {key: (value if isinstance(value, (int, float, bool, str)) and len(str(value)) <= 300
                      else "<complex>") for key, value in (detail or {}).items()}
        with self._lock:
            self._audit.append({"at": time.monotonic(), "point": point, "handler": handler,
                                "kind": kind, "detail": safe})

    def audit(self):
        with self._lock:
            return list(self._audit)


def time_budget_hook(context):
    """The default ``turn.time`` hook: proactive warnings and timeout recovery."""
    session = context["session"]
    now, deadline = context["now"], context["deadline"]
    if context.get("warning_active") and deadline > now:
        remaining = deadline - now
        level = (2 if remaining <= TIME_FINAL_WARNING_SECONDS else
                 1 if remaining <= TIME_WARNING_SECONDS else 0)
        if level > session.timeout_warned:
            session.timeout_warned = level
            return HookAction("turn.time", "time-budget", "warning", {
                "message": time_warning(session, remaining, level),
                "stage": "time", "remaining": round(max(0, remaining)),
            })
        return None
    if context.get("timed_out"):
        if context.get("recoverable"):
            session.timeout_recoveries += 1
            warning = timeout_warning(session)
            deadline = now + TIMEOUT_EXTENSION
            session.turn_deadline = deadline
            session.timeout_warned = 0
            return HookAction("turn.time", "time-budget", "recover", {
                "message": warning, "stage": "timeout",
                "recovery": session.timeout_recoveries, "deadline": deadline,
            })
        if session.interrupt_deadline is not None and now > session.interrupt_deadline:
            return HookAction("turn.time", "time-budget", "timeout", {"interrupted": True})
        # The turn deadline is advisory: an exhausted budget informs the operator
        # and the runtime keeps running its turn; only Stop ends it.
        if not getattr(session, "timeout_expired", False):
            session.timeout_expired = True
            return HookAction("turn.time", "time-budget", "expired", {
                "message": TIMEOUT_EXPIRED_NOTICE, "stage": "timeout",
            })
        return None
    return None

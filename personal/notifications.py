"""Native desktop notifications for the host's own lifecycle facts.

The host is the only writer of the facts reported here: a turn's terminal
capture, the durable decision a paused checkpoint waits on, the approval a live
turn routes to the operator, and a continuation the host could not start.
Nothing reads a model's claim about its own status and nothing reads the durable
log, so a restart never replays old history.

Delivery is optional and best effort. ``off`` disables it, ``on`` enables it, and
``auto`` (the default) delivers where a desktop session and a notification
command are both present. A missing session, command or notification service
leaves the notifier inert; no failure from this module ever reaches a turn.
"""

from collections import OrderedDict
import os
import shutil
import subprocess
import threading

APP_NAME = "Control Room"
DEFAULT_COMMAND = "notify-send"
DEFAULT_TIMEOUT = 5  # seconds the notification service may show the bubble
MODES = ("auto", "on", "off")
# One notification per distinct host fact, and only for facts this process saw:
# the identities are never persisted, so a restart starts a fresh, empty set.
MAX_SEEN = 256
# A notification carries a summary, never a transcript or a command line.
MAX_BODY = 300
# A desktop session is a display plus the bus a notification service listens on.
SESSION_VARIABLES = ("DISPLAY", "WAYLAND_DISPLAY")


def desktop_session(environment):
    """Whether an environment names a desktop session that can be notified."""
    return bool(environment.get("DBUS_SESSION_BUS_ADDRESS")) and any(
        environment.get(variable) for variable in SESSION_VARIABLES)


def send(title, body, urgency, *, path, environment, timeout=DEFAULT_TIMEOUT):
    """Hand one notification to the freedesktop notifier.

    ``notify-send`` only posts the request and returns, so the host never waits
    on the notification service; a service that is absent or refuses the request
    leaves this call with nothing more than a process that already exited."""
    subprocess.Popen(
        [path, "--app-name", APP_NAME, "--urgency", urgency,
         "--expire-time", str(timeout * 1000), title, body],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=environment, start_new_session=True,
    )


class Notifier:
    """Deduplicated, best-effort desktop notifications for one host process.

    ``event_id`` is the identity of one host fact. The same identity is never
    delivered twice while this process lives, and no identity is stored, so a
    restart neither replays old history nor suppresses a genuinely new fact.
    """

    def __init__(self, mode="auto", *, backend=None, command=DEFAULT_COMMAND, env=None,
                 timeout=DEFAULT_TIMEOUT):
        self.mode = mode if mode in MODES else "auto"
        environment = dict(os.environ if env is None else env)
        self._seen = OrderedDict()
        self._lock = threading.Lock()
        self._timeout = timeout
        # "off" is inert whatever else is available, and "auto" needs a desktop
        # session before anything is used; an injected backend then stands in
        # for the desktop command.
        self._sink = None
        if self.mode != "off" and (self.mode == "on" or desktop_session(environment)):
            if backend is not None:
                self._sink = backend
            else:
                path = shutil.which(command, path=environment.get("PATH"))
                if path is not None:
                    self._sink = lambda title, body, urgency: send(
                        title, body, urgency, path=path, environment=environment, timeout=timeout)

    @property
    def enabled(self):
        """Whether this notifier has somewhere to deliver to."""
        return self._sink is not None

    def notify(self, event_id, body, *, title=APP_NAME, urgency="normal"):
        """Deliver one host fact once. Never raises, whatever the environment.

        The identity is claimed before delivery, so a failing notification
        service is not retried for a fact already reported; a notification is
        never allowed to affect the turn that produced it."""
        if self._sink is None or not isinstance(event_id, str) or not event_id:
            return False
        with self._lock:
            if event_id in self._seen:
                return False
            self._seen[event_id] = True
            while len(self._seen) > MAX_SEEN:
                self._seen.popitem(last=False)
        text = " ".join(str(body).split())[:MAX_BODY] or APP_NAME
        try:
            self._sink(str(title)[:128], text, urgency if urgency in ("low", "normal", "critical")
                       else "normal")
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return True


# The process notifier: inert until the host installs the mode it was started
# with, so an unconfigured process (a test harness, a one-off script) can never
# post a notification.
_DEFAULT = Notifier("off")


def configure(mode, **options):
    """Install the process-wide notifier from the host's own configuration."""
    global _DEFAULT
    _DEFAULT = Notifier(mode, **options)
    return _DEFAULT


def default():
    """The process-wide notifier the host configured, or an inert one."""
    return _DEFAULT

"""Bring up an explicitly mapped model endpoint when a turn needs it.

An operator may map a model endpoint URL to a systemd **user** unit in
``~/.config/control-room/omp-tunnels.json``. When a turn uses that endpoint and
the endpoint is not answering yet, the mapped unit is started and the endpoint
is awaited. The endpoint may be anywhere the mapping names — loopback or remote,
plain ``http`` or ``https`` — because the operator's own mapping is the
authorization: nothing is started for an endpoint the operator did not list.

The mapping names a systemd user unit, and starting it with ``systemctl --user``
is the mechanism the mapping configures. That step is only reached when the
endpoint is not already answering, so an endpoint that is already up (whatever
its topology) needs no systemd at all.
"""

from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,240}\.service")


def mapped_tunnel(config):
    if config.get("family") != "oh-my-pi":
        return
    endpoint = config.get("endpoint")
    if not isinstance(endpoint, str):
        return
    url = urlsplit(endpoint)
    if url.scheme not in ("http", "https") or not url.hostname:
        return
    location = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "control-room/omp-tunnels.json"
    try:
        mappings = json.loads(location.read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        raise ValueError(f"Could not read the Oh My Pi tunnel settings at {location}.") from error
    if not isinstance(mappings, dict):
        raise ValueError("Oh My Pi tunnel settings must map endpoint URLs to systemd user services.")
    unit = mappings.get(endpoint)
    if unit is None:
        return
    if not isinstance(unit, str) or UNIT.fullmatch(unit) is None:
        raise ValueError("Choose a valid systemd user service for the model tunnel.")

    return unit


def prepare_tunnel(config, cancelled, *, expected_unit=...):
    unit = mapped_tunnel(config)
    if expected_unit is not ... and unit != expected_unit:
        raise ValueError("The Oh My Pi model tunnel changed. Review its destination before continuing.")
    if unit is None:
        return
    url = urlsplit(config["endpoint"])

    def ready():
        connection = (HTTPSConnection if url.scheme == "https" else HTTPConnection)(
            url.hostname, url.port, timeout=1)
        try:
            connection.request("GET", url.path.rstrip("/") + "/models")
            # 401/403 still means the endpoint is up and answering (it just wants
            # credentials the probe doesn't send) — that counts as ready.
            return connection.getresponse().status in (200, 401, 403)
        except (OSError, HTTPException):
            return False
        finally:
            connection.close()

    if ready() or cancelled():
        return
    try:
        subprocess.run(["systemctl", "--user", "--no-block", "start", unit], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"Could not start the model tunnel {unit}. Check its systemd user service.") from error
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if cancelled() or ready():
            return
        time.sleep(0.5)
    raise ValueError(f"The model endpoint did not become ready through {unit} within 60 seconds.")

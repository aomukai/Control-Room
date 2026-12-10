"""Bring up an explicitly mapped loopback model endpoint when a turn needs it."""

from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit


def mapped_tunnel(config):
    if config.get("family") != "oh-my-pi" or not config.get("recallLocal"):
        return
    endpoint = config["endpoint"]
    url = urlsplit(endpoint)
    if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost", "::1"):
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
    if not isinstance(unit, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,240}\.service", unit):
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
        connection = HTTPConnection(url.hostname, url.port, timeout=1)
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

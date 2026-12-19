#!/usr/bin/env python3
"""Install and manage the local Control Room systemd user service."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

APP = Path(__file__).resolve().parent
RUNNER = APP / "run.sh"
UNIT = "control-room.service"
MANIFEST = "# control-room launch "
DEFAULT_PORT = 8765


def absolute(path):
    return Path(os.path.abspath(Path(path).expanduser()))


def xdg(variable, fallback):
    return absolute(os.environ.get(variable) or fallback)


def unit_path():
    return xdg("XDG_CONFIG_HOME", Path.home() / ".config") / "systemd/user" / UNIT


def unit_word(value):
    """Quote a systemd word without invoking a shell or expanding specifiers."""
    value = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Service paths and arguments cannot contain control characters.")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def model_source(option):
    explicit = option or os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE")
    candidates = ([absolute(explicit)] if explicit else
                  [APP / "dependencies/mycelium", APP.parent / "Mycelium", Path.home() / "Ninereeds/Mycelium"])
    for root in candidates:
        if (root / "mycelium/store.py").is_file():
            return root
    raise ValueError("Choose the Mycelium source with --mycelium-source.")


def service_path():
    home = Path.home()
    dirs = [
        str(home / ".local/bin"), str(home / ".npm-global/bin"), str(home / ".bun/bin"),
        *os.environ.get("PATH", "").split(os.pathsep), "/usr/local/bin", "/usr/bin", "/bin",
    ]
    npm_prefix = os.environ.get("NPM_CONFIG_PREFIX")
    if npm_prefix and Path(npm_prefix).is_absolute():
        dirs.insert(1, str(Path(npm_prefix) / "bin"))
    return os.pathsep.join(dict.fromkeys(path for path in dirs if os.path.isabs(path)))


def configuration(options):
    if not 1 <= options.port <= 65535:
        raise ValueError("The service port must be between 1 and 65535.")
    store = absolute(options.data_root) if options.data_root else (
        xdg("XDG_DATA_HOME", Path.home() / ".local/share") / "control-room/personal"
    )
    argv = [
        "--port", str(options.port),
        "--data-root", str(store),
        "--mycelium-source", str(model_source(options.mycelium_source)),
    ]
    for workspace in options.workspace:
        argv.extend(("--workspace", str(absolute(workspace))))
    for model in options.omp_model:
        argv.extend(("--omp-model", model))
    if options.agent_runtimes:
        argv.extend(("--agent-runtimes", str(absolute(options.agent_runtimes))))
    if options.core_registries:
        argv.extend(("--core-registries", str(absolute(options.core_registries))))
    if options.notifications:
        argv.extend(("--notifications", options.notifications))
    environment = {"PATH": service_path()}
    python = os.environ.get("CONTROL_ROOM_PYTHON")
    if python:
        environment["CONTROL_ROOM_PYTHON"] = str(absolute(python)) if "/" in python else python
    return {"app": str(APP), "cwd": str(Path.cwd()), "args": argv, "env": environment, "port": options.port}


def render(settings):
    argv = ["/usr/bin/env", "-C", settings["cwd"], str(RUNNER), *settings["args"], "--service"]
    command = " ".join(unit_word(word) for word in argv)
    environment = "\n".join(f"Environment={unit_word(f'{key}={value}')}"
                            for key, value in settings["env"].items())
    return f"""{MANIFEST}{json.dumps(settings, ensure_ascii=True, separators=(",", ":"))}
[Unit]
Description=Control Room local website

[Service]
Type=simple
{environment}
ExecStart=:{command}
Restart=on-failure
RestartSec=2s
KillSignal=SIGINT
KillMode=mixed
TimeoutStopSec=20s

[Install]
WantedBy=default.target
"""


def systemctl(*args, quiet=False, require_success=True):
    return subprocess.run(
        ["systemctl", "--user", *args], check=require_success,
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=subprocess.DEVNULL if quiet else None,
    ).returncode


def install(options):
    path = unit_path()
    updated = render(configuration(options))
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    if previous is not None and not previous.startswith(MANIFEST):
        raise ValueError(f"A different service already occupies {path}.")
    running = previous is not None and systemctl("is-active", "--quiet", UNIT,
                                                quiet=True, require_success=False) == 0
    if updated != previous:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".control-room-",
                                dir=path.parent, delete=False) as file:
            candidate = Path(file.name)
            try:
                file.write(updated)
                file.flush()
                os.fsync(file.fileno())
                os.replace(candidate, path)
            finally:
                candidate.unlink(missing_ok=True)
    systemctl("daemon-reload")
    systemctl("enable", "--now", UNIT)
    if running and updated != previous:
        systemctl("restart", UNIT)


def pairing(options):
    try:
        with unit_path().open(encoding="utf-8") as file:
            first = file.readline(64 * 1024)
    except FileNotFoundError:
        raise ValueError("Install the Control Room user service first.") from None
    if not first.startswith(MANIFEST):
        raise ValueError("The installed service has no Control Room launch configuration.")
    try:
        settings = json.loads(first.removeprefix(MANIFEST))
        if settings["app"] != str(APP):
            raise ValueError()
        command = [str(RUNNER), *settings["args"], "--print-launch-url"]
        env = {**os.environ, **settings["env"]}
        if "CONTROL_ROOM_PYTHON" not in settings["env"]:
            env.pop("CONTROL_ROOM_PYTHON", None)
        result = subprocess.run(
            command, cwd=settings["cwd"], env=env, check=True, timeout=15,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        url = result.stdout.strip()
        target = urlsplit(url)
        port = settings["port"]
        host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
        if (
            target.scheme != "http" or target.netloc != host
            or not re.fullmatch(r"/open/[A-Za-z0-9_.-]{16,128}", target.path)
            or target.query or target.fragment
        ):
            raise ValueError()
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise ValueError("Could not obtain a private Control Room link. Check the service status.") from None
    if options.print:
        print(url)
        return
    browser = shutil.which("xdg-open")
    if not browser:
        raise ValueError("Use open --print to get a private link for your browser.")
    subprocess.Popen([browser, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    setup = actions.add_parser("install", help="install, enable and start the local user service")
    setup.add_argument("--port", type=int, default=DEFAULT_PORT)
    setup.add_argument("--data-root")
    setup.add_argument("--mycelium-source")
    setup.add_argument("--workspace", action="append", default=[])
    setup.add_argument("--agent-runtimes")
    setup.add_argument("--core-registries",
                       help="JSON file of trusted Control Room registries whose core cards this host may run")
    setup.add_argument("--omp-model", action="append", default=[], metavar="PROVIDER/MODEL")
    setup.add_argument("--notifications", choices=("auto", "on", "off"), default=None,
                       help="desktop notifications for the installed service")
    opening = actions.add_parser("open", help="pair this browser with the running service")
    opening.add_argument("--print", action="store_true", help="print the private link to this terminal")
    actions.add_parser("start", help="start the installed user service")
    actions.add_parser("stop", help="stop the running user service")
    actions.add_parser("status", help="show service state")
    options = parser.parse_args()
    try:
        if options.action == "install":
            install(options)
        elif options.action == "open":
            pairing(options)
        elif options.action == "status":
            return systemctl("status", "--no-pager", "--lines=0", UNIT, require_success=False)
        else:
            systemctl(options.action, UNIT)
    except subprocess.CalledProcessError as error:
        return error.returncode
    except (OSError, ValueError) as error:
        parser.exit(1, f"Control Room service: {error}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Opt-in Linux proof that a real Move Mycelium restarts the host and the interface recovers.

Runs Control Room under a disposable systemd **user** unit of its own, with a
private data root, a private Mycelium target and a private browser profile, then
drives the real Settings storage section in headless Firefox: the move stops and
starts that unit while the page observes the operation, and the page reloads
itself into the relocated installation once the restarted host reports the new
root. The production `control-room.service` is never touched, and its MainPID is
asserted unchanged on both sides of the move.

Requirements: Linux with a systemd user manager (`XDG_RUNTIME_DIR` set),
`systemctl --user`, Firefox at /usr/bin/firefox and a Mycelium source checkout.
Run it explicitly, with a disposable TMPDIR, for example:

    TMPDIR=/tmp/cr-proof CONTROL_ROOM_MYCELIUM_SOURCE=~/Ninereeds/Mycelium \\
        .venv/bin/python personal/tests/storage_host_restart.py
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))

from storage_firefox import firefox  # noqa: E402  (the shared browser plumbing)

UNIT = "cr-storage-proof"
PRODUCTION = "control-room"
HOST = Path(__file__).resolve().parents[1] / "host.py"
# The systemd user manager reads ~/.config/systemd/user of the *account*, and its
# environment is not this process's: an agent session can run with HOME remapped
# to a private profile, so derive the account home from the password database.
ACCOUNT_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
UNIT_DIR = ACCOUNT_HOME / ".config/systemd/user"


def environment(runtime):
    """The session environment for `systemctl --user` and for the unit itself."""
    return {
        "PATH": os.environ["PATH"],
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
    }


def systemctl(*arguments, env):
    return subprocess.run(["systemctl", "--user", *arguments],
                          env=env, capture_output=True, text=True)


def main_pid(unit, env):
    return systemctl("show", unit, "-p", "MainPID", "--value", env=env).stdout.strip()


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_port(port, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), 2):
                return True
        except OSError:
            time.sleep(.2)
    return False


def unit_text(python, base, port, source, runtime):
    home = base / "home"
    home.mkdir(exist_ok=True)
    return "\n".join((
        "[Unit]",
        "Description=Control Room storage restart proof (disposable)",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={HOST.parent}",
        "Environment=PYTHONDONTWRITEBYTECODE=1",
        f"Environment=HOME={home}",
        f"Environment=XDG_CONFIG_HOME={home / '.config'}",
        f"Environment=XDG_DATA_HOME={home / '.local/share'}",
        f"Environment=XDG_CACHE_HOME={home / '.cache'}",
        f"Environment=XDG_RUNTIME_DIR={runtime}",
        f"Environment=DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
        f"ExecStart={python} -B {HOST} --port {port} --data-root {base / 'data'} "
        f"--mycelium-source {source}",
        "Restart=no",
        "",
    ))


def launch_url(python, base, port, env):
    """The private pairing link for the running proof host.

    Printed by the host itself; the journal the unit wrote at startup is the
    fallback when that call fails."""
    result = subprocess.run([python, "-B", str(HOST), "--data-root", str(base / "data"),
                             "--port", str(port), "--print-launch-url"],
                            cwd=base, env={**env, "PYTHONDONTWRITEBYTECODE": "1"},
                            capture_output=True, text=True)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip().splitlines()[-1]
    log = systemctl("status", UNIT, "-o", "cat", "--no-pager", env=env).stdout
    log += systemctl("show", UNIT, "-p", "ExecMainStatus", "--value", env=env).stdout
    journal = subprocess.run(["journalctl", "--user", "-u", UNIT, "-o", "cat", "--no-pager"],
                             env=env, capture_output=True, text=True).stdout
    for line in reversed(journal.splitlines()):
        found = re.search(r"http://\S+/open/\S+", line)
        if found:
            return found.group(0)
    raise RuntimeError(f"No pairing link for {UNIT}.\n{result.stderr}{log}")


def exercise(base, url, command):
    """Drive the real interface through a move, a host restart and a reload."""
    target = base / "target-parent" / "mycelium"
    (base / "target-parent").mkdir()

    def js(code):
        return command("ExecuteScript", script="const el=id=>document.getElementById(id);" + code,
                       args=[], newSandbox=True, sandbox="default", line=1, filename="storage-proof.js")

    def wait(condition, tries=120):
        # The host is stopped and started mid-flight, so a poll may fail — or the
        # document may be replaced under the script — while the move runs.
        for _ in range(tries):
            try:
                if js("return " + condition):
                    return
            except Exception:  # noqa: BLE001 - driving a page that is restarting
                pass
            time.sleep(.25)
        raise AssertionError(condition)

    def page_json(path):
        """A JSON answer the relocated page itself fetched, after the reload.

        The answer is parked on the document, not on a window global: every
        ExecuteScript call runs in its own sandbox, so globals do not persist."""
        js("document.body.dataset.proofResult='';"
           f"fetch({json.dumps(path)}).then(r=>r.json())"
           ".then(d=>document.body.dataset.proofResult=JSON.stringify(d))"
           ".catch(e=>document.body.dataset.proofResult=JSON.stringify({error:String(e)}));")
        wait("document.body.dataset.proofResult")
        return json.loads(js("return document.body.dataset.proofResult"))

    # Onboarding: a fresh installation with one registered mind.
    command("Navigate", url=url)
    wait("!el('start-ai-form').hidden")
    js("el('setup-storage').click()")
    wait("el('storage-setup-dialog').open && "
         "el('storage-roots').textContent.includes('volume identity checked')")
    js("el('setup-storage-close').click()")
    wait("el('settings-view').contains(el('storage-settings'))")
    js("el('setup-conversation-core').value='later'; el('personal-ai-name').value='Fixture'; "
       "el('start-ai-button').click()")
    wait("document.body.dataset.hasMind==='true'")
    command("Navigate", url=url.split("/open/")[0] + "/#storage-settings")
    command("Refresh")
    wait("!el('settings-view').hidden && !el('storage-panel-minds').hidden && "
         "!el('storage-upgrade').open && el('storage-roots').textContent.length>0")
    before = json.loads(js("return JSON.stringify(el('storage-roots').textContent)"))
    assert "inside the application data folder" in before, before

    js(f"el('storage-root-path').value={json.dumps(str(target))}; el('storage-root-check').click()")
    wait("el('storage-migrate').disabled===false", tries=200)
    js("el('storage-migrate').click()")
    wait("el('storage-migrate-dialog').open && el('storage-migrate-move').hidden===false")
    js("el('storage-migrate-move').click()")
    wait("el('storage-progress').open")
    # The marker outlives a poll but not the document: its disappearance is the
    # proof that the interface reloaded itself rather than only closing the dialog.
    js("document.body.dataset.proof='sent'")
    wait("document.body.dataset.proof===undefined && !el('storage-progress').open", tries=600)

    storage = page_json("/api/storage")
    assert storage.get("error") is None, storage
    assert storage["roots"]["mycelium"] == str(target), storage["roots"]
    assert storage["roots"]["legacy"] is False, storage["roots"]
    assert storage["minds"][0]["layout"] == "manifest", storage["minds"]
    assert storage["minds"][0]["path"].startswith(str(target)), storage["minds"]
    operation = page_json("/api/storage/operation")
    assert operation.get("error") is None, operation
    steps = {step["name"]: step.get("state") for step in operation["steps"]}
    assert operation["state"] == "done", operation
    assert operation["target"] == str(target), operation
    assert all(steps.get(name) == "done" for name in ("stop", "relocate", "migrate", "start")), steps
    return {"target": str(target), "steps": steps, "before": before}


def main():
    source = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))
    if not (source / "mycelium/store.py").is_file():
        raise SystemExit("Set CONTROL_ROOM_MYCELIUM_SOURCE to a Mycelium checkout.")
    if not Path("/usr/bin/firefox").exists():
        raise SystemExit("This proof needs /usr/bin/firefox.")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env = environment(runtime)
    python = sys.executable
    unit_path = UNIT_DIR / f"{UNIT}.service"
    proof = launch = None
    # The stack is entered second so its callbacks — browser, then the unit — run
    # before the temporary directory is removed from under the running unit.
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as folder, ExitStack() as stack:
        base = Path(folder).resolve()
        port = free_port()

        def cleanup():
            systemctl("stop", UNIT, env=env)
            systemctl("disable", UNIT, env=env)
            unit_path.unlink(missing_ok=True)
            systemctl("daemon-reload", env=env)
        stack.callback(cleanup)

        production_before = main_pid(PRODUCTION, env)
        if not production_before or production_before == "0":
            raise SystemExit(f"{PRODUCTION} is not running; the proof needs it as the untouched reference.")
        UNIT_DIR.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(unit_text(python, base, port, source, runtime), encoding="utf-8")
        result = systemctl("daemon-reload", env=env)
        if result.returncode != 0:
            raise SystemExit(f"systemctl --user daemon-reload failed: {result.stderr}")
        result = systemctl("start", UNIT, env=env)
        if result.returncode != 0:
            raise SystemExit(f"Could not start {UNIT}: {result.stderr}")
        if not wait_port(port):
            raise SystemExit(f"{UNIT} did not answer on {port}.")
        proof = main_pid(UNIT, env)
        launch = launch_url(python, base, port, env)

        command = firefox(stack, base)
        report = exercise(base, launch, command)

        proof_after = main_pid(UNIT, env)
        production_after = main_pid(PRODUCTION, env)
        assert production_after == production_before, (production_before, production_after)
        assert proof_after != proof and proof_after != "0", (proof, proof_after)
        print(f"Host restart proof passed: {UNIT} {proof} -> {proof_after}, "
              f"{PRODUCTION} MainPID {production_before} unchanged, "
              f"relocated to {report['target']} with steps {report['steps']}")


if __name__ == "__main__":
    main()

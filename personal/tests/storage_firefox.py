"""Opt-in Linux smoke test. Run with a private TMPDIR and CONTROL_ROOM_MYCELIUM_SOURCE.

Uses Firefox's built-in Marionette protocol and a disposable paired Control Room
host. No running browser, WebDriver installation or vendor account is required.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time


def launch(stack, base, command):
    env = os.environ.copy()
    for key in ("HOME", "TMPDIR", "TMP", "TEMP", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        env[key] = str(base)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    child = stack.enter_context(subprocess.Popen(
        command, cwd=base, env=env, text=True,
        stdout=subprocess.PIPE if command[0] == sys.executable else subprocess.DEVNULL))

    def stop():
        if child.poll() is None:
            child.send_signal(signal.SIGINT if command[0] == sys.executable else signal.SIGTERM)
            try:
                child.wait(15)
            except subprocess.TimeoutExpired:
                child.kill()
    stack.callback(stop)
    return child


def firefox(stack, base):
    profile = base / "profile"
    profile.mkdir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (profile / "user.js").write_text(f'user_pref("marionette.port", {port});\n')
    browser = launch(stack, base, ["/usr/bin/firefox", "--no-remote", "--headless", "--profile",
                                  str(profile), "--marionette", "about:blank"])
    for _ in range(150):
        if browser.poll() is not None:
            raise RuntimeError("Firefox exited before startup.")
        try:
            connection = stack.enter_context(socket.create_connection(("127.0.0.1", port), 30))
            break
        except OSError:
            time.sleep(.1)
    else:
        raise TimeoutError("Firefox startup")
    stream = stack.enter_context(connection.makefile("rb"))

    def read():
        size = bytearray()
        while (c := stream.read(1)) != b":":
            if not c.isdigit() or len(size) >= 8:
                raise ValueError("Invalid Marionette message")
            size.extend(c)
        return json.loads(stream.read(int(size)))

    def command(name, **params):
        data = json.dumps([0, 1, "WebDriver:" + name, params]).encode()
        connection.sendall(str(len(data)).encode() + b":" + data)
        _, _, error, result = read()
        if error:
            raise RuntimeError(error["message"])
        return result.get("value")

    if read()["applicationType"] != "gecko":
        raise RuntimeError("Expected Firefox")
    command("NewSession", capabilities={"alwaysMatch": {}})
    return command


def exercise(base, url, command):
    def js(code):
        return command("ExecuteScript", script="const el=id=>document.getElementById(id);" + code,
                       args=[], newSandbox=True, sandbox="default", line=1, filename="storage-test.js")

    def wait(condition):
        for _ in range(120):
            if js("return " + condition):
                return
            time.sleep(.15)
        raise AssertionError(condition)

    command("Navigate", url=url)
    wait("!el('start-ai-form').hidden")
    js("el('setup-storage').click()")
    wait("el('storage-setup-dialog').open && el('storage-roots').textContent.includes('Volume')")
    js("el('setup-storage-close').click()")
    wait("el('settings-view').contains(el('storage-settings'))")
    js("el('setup-conversation-core').value='later'; el('personal-ai-name').value='Fixture'; "
       "el('start-ai-button').click()")
    wait("document.body.dataset.hasMind==='true'")
    # Simulate an existing legacy user opening the new Settings for the first time.
    js("localStorage.removeItem('control-room.storage-notice.v1')")
    command("Refresh")
    wait("el('storage-upgrade').open")
    js("el('storage-later').click(); el('btn-explorer-compendium').click()")
    wait("el('btn-explorer-compendium').getAttribute('aria-pressed')==='true' && el('settings-view').scrollTop>0")
    js("el('memory-text').value='Phase Five disposable probe'; el('remember-button').click()")
    wait("el('recall-memories').textContent.includes('disposable probe')")
    js("el('recall-memories').querySelector('summary').click()")
    wait("el('recall-memories').querySelector('details').open && "
         "el('recall-memories').querySelector('details').innerText.length>40")
    js("el('recall-query').value='disposable'; el('recall-form').requestSubmit()")
    wait("el('recall-status').textContent.includes('matching') && "
         "el('recall-memories').textContent.includes('disposable probe')")
    js("el('storage-tab-backups').click()")
    wait("el('btn-explorer-compendium').getAttribute('aria-pressed')==='false' && "
         "el('backup-policy').textContent.includes('suspended')")
    js("el('backup-now').click()")
    wait("el('backup-minds').textContent.includes('Digest checked')")
    js("el('storage-tab-runtime').click()")
    wait("el('runtime-delete').disabled && el('runtime-summary').textContent.includes('disabled')")
    command("Navigate", url=url.split("/open/")[0] + "/#storage-settings")
    command("Refresh")
    wait("!el('settings-view').hidden && !el('storage-panel-minds').hidden && !el('storage-upgrade').open")
    wait("el('storage-minds').textContent.includes('Preview migration')")
    js("el('storage-minds').querySelector('button').click()")
    wait("el('migration-plan').innerText.includes('separate')")
    js("el('storage-root-path').value=" + json.dumps(str(base / "independent")) +
       "; el('storage-root-check').click()")
    wait("el('storage-root-status').textContent.includes('Free space')")
    js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'3',altKey:true}))")
    wait("el('btn-explorer-compendium').getAttribute('aria-pressed')==='true'")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as folder, ExitStack() as resources:
        base = Path(folder).resolve()
        host = launch(resources, base, [sys.executable, str(Path(__file__).resolve().parents[1] / "host.py"),
                                        "--port", "0", "--data-root", str(base / "data")])
        launch_url = host.stdout.readline().strip().split()[-1]
        exercise(base, launch_url, firefox(resources, base))
        print("Firefox storage smoke test passed")

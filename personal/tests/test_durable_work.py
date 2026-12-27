import json
import os
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import durable_work as work


class WorkTest(unittest.TestCase):
    def test_scope_and_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = work.scope(tmp, "store", "conversation", "workspace")
            job = root / "build"
            job.mkdir(parents=True)
            work.publish(job / "request", dict(description="build", cwd=tmp,
                                               argv=[sys.executable, "-c", "exit(7)"]))
            work.worker(job)
            self.assertEqual(work.listing(root)[0]["state"], "failed")
            self.assertIn('"exit": 7', work.briefing(root))
            for other in (("other", "conversation", "workspace"),
                          ("store", "other", "workspace"), ("store", "conversation", "other")):
                self.assertEqual(work.listing(work.scope(tmp, *other)), [])
            with self.assertRaises(ValueError):
                work.start(root, "build", "different", ["echo"])
            with self.assertRaises(ValueError):
                work.start(root, "../escape", "bad", ["echo"])

    @unittest.skipUnless(sys.platform == "linux", "Linux user services")
    def test_kill_launcher_and_rejoin(self):
        import shutil
        if not shutil.which("systemd-run") or subprocess.run(
                ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL).returncode:
            self.skipTest("no systemd user manager")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            script = ("import time, pathlib; print('started', flush=True); "
                      "p=pathlib.Path('release'); end=time.monotonic()+10\n"
                      "while not p.exists() and time.monotonic()<end: time.sleep(.05)\n"
                      "print('finished')")
            argv = [sys.executable, "-c", script]
            launcher = ("import sys, time, pathlib; sys.path.insert(0, sys.argv[1]); "
                        "import durable_work as w; "
                        "s=w.TurnWork(pathlib.Path.cwd(), pathlib.Path.cwd()); "
                        "print(s.address, flush=True); time.sleep(20)")
            client = Path(work.__file__).with_name("work_client.py")
            command = [sys.executable, "-B", client, "start", "proof", "proof", "--", *argv]
            with subprocess.Popen([sys.executable, "-B", "-c", launcher,
                                   str(client.parent)], stdout=subprocess.PIPE,
                                  text=True, cwd=root) as process:
                try:
                    address = process.stdout.readline().strip()
                    self.assertTrue(address.startswith("/tmp/cr-work-"))
                    self.addCleanup(shutil.rmtree, Path(address).parent, True)
                    subprocess.check_output(command, cwd=root,
                                            env=dict(os.environ, CONTROL_ROOM_WORK_SOCKET=address))
                    log = root / "proof/output"
                    for _ in range(100):
                        if log.exists() and log.stat().st_size:
                            break
                        time.sleep(.05)
                    self.assertEqual(log.read_text(), "started\n")
                    self.assertIsNone(process.poll())
                finally:
                    process.kill()
                    process.wait()
            self.assertEqual(work.listing(root)[0]["state"], "running")
            (root / "release").touch()
            for _ in range(100):
                if (root / "proof/result").exists():
                    break
                time.sleep(.05)
            original = work.listing(root)[0]
            self.assertEqual(original["exit"], 0)
            with closing(work.TurnWork(root, root)) as successor:
                retry = subprocess.check_output(command, cwd=root,
                                                env=dict(os.environ, CONTROL_ROOM_WORK_SOCKET=successor.address))
            self.assertEqual(json.loads(retry), original)
            self.assertEqual(log.read_text(), "started\nfinished\n")

    @unittest.skipUnless(sys.platform == "linux", "Linux native IDE")
    def test_protocol_switch_and_confinement(self):
        from native_runtime import Runtime
        from acp_runtime import ACPRuntime

        with tempfile.TemporaryDirectory() as tmp, patch("shutil.which", return_value="systemd-run"):
            root = Path(tmp)
            workspace = root / "project"
            workspace.mkdir()
            for adapter, native in [(Runtime, True), (ACPRuntime, True), (ACPRuntime, False)]:
                runtime = object.__new__(adapter)
                runtime._data_root = root
                session = SimpleNamespace(native=native, workspace="grant", mycelium="store",
                                          conversation="chat", path=workspace, editor_context="initial",
                                          work_service=None)
                def run(turn, *args):
                    if not native:
                        self.assertIsNone(turn.work_service)
                        self.assertEqual(turn.editor_context, "initial")
                        return
                    service = turn.work_service
                    self.assertIn("work_client.py", turn.editor_context)
                    self.assertRaises(ValueError, service.dispatch, dict(action="list", root=tmp))
                    self.assertRaises(ValueError, service.dispatch, dict(
                        action="start", cwd=tmp, command=["true"], description="test", id="outside"))
                    if adapter is Runtime:
                        job = service.root / "first"
                        job.mkdir(parents=True)
                        work.publish(job / "request", dict(description="shared build"))
                        work.publish(job / "result", dict(exit=0, finished=1))
                    else:
                        self.assertIn("shared build", turn.editor_context)
                        self.assertEqual(service.dispatch({"action": "list"})[0]["state"], "done")
                runtime._run = Mock(side_effect=run)
                runtime._run_with_work(session, None, "", [])
                runtime._run.assert_called_once()
                self.assertIsNone(session.work_service)

    @unittest.skipUnless(sys.platform == "linux", "Linux user services")
    def test_local_restart(self):
        import shutil
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from openai_provider import OpenAICompatible
        from helper_dispatch import local_spec
        if not shutil.which("systemd-run") or subprocess.run(
                ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL).returncode:
            self.skipTest("no systemd user manager")
        calls = []
        ready, release = threading.Event(), threading.Event()

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                ready.set()
                release.wait(10)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(dict(choices=[dict(message=dict(
                    content=f"reply {len(calls)}"), finish_reason="stop")])).encode())

        with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Endpoint) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                agents = Mock()
                agents.providers = OpenAICompatible(tmp)
                provider = agents.providers.configure(dict(name="Test", models=["test"],
                    baseUrl=f"http://127.0.0.1:{server.server_port}/v1"))
                agents.conversations.presets.list.return_value = [
                    dict(id="test", endpoint=provider["id"], model="test")]
                workspace = Path(tmp) / "workspace"
                workspace.mkdir()
                (workspace / "file").write_text("excerpt")
                root = work.scope(tmp, "active", "chat", "ws")
                request = dict(action="local", id="proof", card="test", objective="read", file=["file"])
                with self.assertRaises(ValueError):
                    local_spec(agents, workspace, dict(request, file=["../openai-compatible.json"]))
                spec = local_spec(agents, workspace, request)
                launcher = ("import durable_work as w,sys,time,json,pathlib;"
                            "w.start(pathlib.Path(sys.argv[1]),'proof','read',[],cwd=sys.argv[2],"
                            "inference=json.loads(sys.argv[3]));time.sleep(30)")
                with subprocess.Popen([sys.executable, "-B", "-c", launcher, str(root),
                                       str(workspace), json.dumps(spec)], cwd=Path(work.__file__).parent) as proc:
                    try:
                        self.assertTrue(ready.wait(8), work.briefing(root))
                    finally:
                        proc.kill()
                        proc.wait()
                with closing(work.TurnWork(root, workspace)) as successor:
                    successor.local_spec = lambda r: local_spec(agents, workspace, r)
                    self.assertIn('"state": "running"', work.briefing(root))
                    self.assertEqual(successor.dispatch(request)["state"], "running")
                    def call(*args):
                        client = Path(work.__file__).with_name("work_client.py")
                        return json.loads(subprocess.check_output(
                            [sys.executable, "-B", client, *args],
                            env=dict(os.environ, CONTROL_ROOM_WORK_SOCKET=successor.address)))
                    for _ in range(2):
                        self.assertEqual(call("send", "proof", "once", "follow up"), {"accepted": "once"})
                    release.set()
                    for _ in range(100):
                        if (root / "proof/result").exists():
                            break
                        time.sleep(.05)
                    self.assertEqual(call("read", "proof")["answer"], "reply 2")
                    self.assertEqual(call("local", "proof", "test", "read", "--file", "file")["state"], "done")
                    self.assertNotIn("reply 2", work.briefing(root))
                    with self.assertRaises(ValueError):
                        successor.dispatch(dict(action="send", id="proof", token="late", text="late"))
                    self.assertEqual(len(calls), 2)
                    self.assertIn("excerpt", calls[0]["messages"][0]["content"])
                    self.assertEqual(calls[1]["messages"][-1]["content"], "follow up")
                    work.start(root, "sleep", "sleep", ["sleep", "20"])
                    self.assertEqual(call("stop", "sleep")["state"], "cancelled")
            finally:
                release.set()
                server.shutdown()

    @unittest.skipUnless(sys.platform == "linux", "Linux user services")
    def test_acp_restart(self):
        import shutil
        if not shutil.which("systemd-run") or subprocess.run(
                ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL).returncode:
            self.skipTest("no systemd user manager")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "jobs"
            project = Path(tmp) / "project"
            project.mkdir()
            def git(*args):
                subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)
            git("init")
            (project / "file").write_text("committed")
            git("add", "file")
            git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "initial")
            (project / "file").write_text("dirty")
            script = Path(tmp) / "fixture.py"
            script.write_text("""
import json, sys, time, pathlib, os
for line in sys.stdin:
    msg = json.loads(line)
    method = msg['method']
    if method == 'initialize':
        result = dict(protocolVersion=1)
    elif method == 'session/new':
        assert pathlib.Path('file').read_text() == 'committed'
        result = dict(sessionId='test')
    else:
        text = msg['params']['prompt'][0]['text']
        with open('file','a') as f:
            f.write(text)
        until = time.time()+10
        while not os.path.exists('release') and time.time()<until:
            time.sleep(.05)
        print(json.dumps(dict(method='session/update', params=dict(sessionId='test', update=dict(
            sessionUpdate='agent_message_chunk', content=dict(type='text', text=text))))), flush=True)
        result = dict(stopReason='end_turn')
    print(json.dumps(dict(id=msg['id'], result=result)), flush=True)
""")
            request = dict(action="acp", id="proof", objective="first", command=[sys.executable, str(script)])
            launcher = ("import durable_work as w,sys,time,json,pathlib;"
                        "s=w.TurnWork(pathlib.Path(sys.argv[1]),sys.argv[2]);"
                        "print(s.address,flush=True);time.sleep(30)")
            job = root / "proof"
            checkout = job / "checkout"
            def wait_for(predicate):
                for _ in range(200):
                    if predicate():
                        return
                    time.sleep(.05)
                self.fail((job / "output").read_text() if (job / "output").exists() else "no output")
            with subprocess.Popen([sys.executable, "-B", "-c", launcher, str(root),
                                   str(project)], cwd=Path(work.__file__).parent,
                                  stdout=subprocess.PIPE, text=True) as proc:
                try:
                    address = proc.stdout.readline().strip()
                    self.assertTrue(address.startswith("/tmp/cr-work-"))
                    self.addCleanup(shutil.rmtree, Path(address).parent, True)
                    subprocess.check_call([sys.executable, "-B", Path(work.__file__).with_name("work_client.py"),
                                           "acp", "proof", "first", "--", *request["command"]],
                                          env=dict(os.environ, CONTROL_ROOM_WORK_SOCKET=address),
                                          stdout=subprocess.DEVNULL)
                    wait_for(lambda: (checkout / "file").exists() and "first" in (checkout / "file").read_text())
                finally:
                    proc.kill()
                    proc.wait()
            with closing(work.TurnWork(root, project)) as successor:
                self.assertEqual(successor.dispatch(request)["state"], "running")
                for _ in range(2):
                    successor.dispatch(dict(action="send", id="proof", token="once", text="second"))
                (checkout / "release").touch()
                wait_for(lambda: (job / "result").exists())
                info = successor.dispatch(dict(action="read", id="proof"))
                self.assertEqual(info["answer"], "second")
                self.assertEqual(info["replies"], 2)
                self.assertEqual((checkout / "file").read_text(), "committedfirstsecond")
                self.assertEqual((project / "file").read_text(), "dirty")

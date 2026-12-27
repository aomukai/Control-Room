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

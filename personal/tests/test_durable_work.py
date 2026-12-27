import json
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
                        "w.start(pathlib.Path.cwd(), 'proof', 'proof', sys.argv[2:]); time.sleep(20)")
            with subprocess.Popen([sys.executable, "-B", "-c", launcher,
                                   str(Path(work.__file__).parent), *argv], cwd=root) as process:
                try:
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
            import os
            retry = subprocess.check_output(
                [sys.executable, "-B", work.__file__, "start", "proof", "proof", "--", *argv],
                cwd=root, env=dict(os.environ, CONTROL_ROOM_WORK=tmp))
            self.assertEqual(json.loads(retry), original)
            self.assertEqual(log.read_text(), "started\nfinished\n")

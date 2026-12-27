"""Tests for the no-Bubblewrap direct-launch compatibility matrix.

The real Windows launch is exercised separately on Windows. These tests pin the
platform decision table and the host-path/settings translation without
requiring Bubblewrap or a Windows machine.
"""

import os
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import native_runtime
from agent_sandbox import direct_launch, execution_mode
from yolo import write_settings


class ExecutionModeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _disable_sandbox(self):
        write_settings(self.root, yolo=False, sandbox=False)

    def test_linux_with_bubblewrap_keeps_confined_and_trusted_paths(self):
        self.assertEqual(
            execution_mode(self.root, "opencode", platform="linux", bwrap="/usr/bin/bwrap"),
            "confined",
        )
        self._disable_sandbox()
        self.assertEqual(
            execution_mode(self.root, "opencode", platform="linux", bwrap="/usr/bin/bwrap"),
            "trusted",
        )

    def test_linux_without_bubblewrap_refuses_when_sandbox_enabled(self):
        with self.assertRaisesRegex(RuntimeError, "require Linux Bubblewrap"):
            execution_mode(self.root, "opencode", platform="linux", bwrap="")

    def test_windows_without_bubblewrap_refuses_when_sandbox_enabled(self):
        with self.assertRaisesRegex(RuntimeError, "cannot run on this platform"):
            execution_mode(self.root, "opencode", platform="win32", bwrap="")

    def test_explicit_disable_allows_supported_runtime_only(self):
        self._disable_sandbox()
        for platform in ("linux", "win32"):
            self.assertEqual(
                execution_mode(self.root, "opencode", platform=platform, bwrap=""),
                "direct",
            )

    def test_explicit_disable_keeps_unsupported_runtimes_unavailable(self):
        self._disable_sandbox()
        # Windows direct launch also covers Oh My Pi and the per-card runtimes
        # built from its isolated profiles (plus OpenCode cards).
        for runtime_id in ("oh-my-pi", "omp-card-abc", "opencode-card-abc"):
            self.assertEqual(
                execution_mode(self.root, runtime_id, platform="win32", bwrap=""),
                "direct",
            )
        for runtime_id in (None, "codex", "custom"):
            with self.assertRaisesRegex(RuntimeError, "supported only for OpenCode"):
                execution_mode(self.root, runtime_id, platform="win32", bwrap="")


class DirectLaunchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = self.root / "profile"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.config = self.root / "opencode.json"
        self.config.write_text('{"model": "test"}', encoding="utf-8")
        self.recall = self.root / "recall_stdio.py"
        self.recall.write_text("print('recall')\n", encoding="utf-8")
        self.command = self.root / "opencode.cmd"
        self.command.write_text("@echo off\n", encoding="utf-8")

    def test_copies_settings_maps_paths_and_wraps_windows_cmd(self):
        launch = direct_launch(
            self.profile,
            str(self.workspace),
            str(self.command),
            settings=[
                (self.config, "/profile/.config/opencode/opencode.json"),
                (self.recall, "/runtime/recall_stdio.py"),
            ],
            env={
                "HOME": "/profile",
                "PATH": "/usr/bin:/bin",
                "CONTROL_ROOM_RECALL_URL": "http://127.0.0.1:1234/mcp",
            },
            platform="win32",
        )
        self.assertTrue(launch["argv"][0].lower().endswith(("cmd.exe", "cmd")))
        self.assertEqual(launch["argv"][-1], str(self.command.resolve()))
        self.assertEqual(launch["cwd"], str(self.workspace.resolve()))
        self.assertEqual(
            Path(launch["paths"]["/profile/.config/opencode/opencode.json"]).read_text(),
            '{"model": "test"}',
        )
        self.assertEqual(
            Path(launch["paths"]["/runtime/recall_stdio.py"]).read_text(),
            "print('recall')\n",
        )
        self.assertEqual(launch["env"]["HOME"], str(self.profile.resolve()))
        self.assertEqual(launch["env"]["USERPROFILE"], str(self.profile.resolve()))
        self.assertEqual(launch["env"]["PATH"], os.environ.get("PATH", ""))
        self.assertEqual(launch["env"]["TEMP"], str(self.profile.resolve() / "ide-tmp"))
        self.assertEqual(launch["env"]["CONTROL_ROOM_RECALL_URL"], "http://127.0.0.1:1234/mcp")

    def test_exe_is_not_wrapped_and_workspace_can_be_absent(self):
        exe = self.root / "opencode.exe"
        exe.write_bytes(b"MZfake")
        launch = direct_launch(
            self.profile,
            None,
            str(exe),
            settings=[],
            env={},
            platform="win32",
        )
        self.assertEqual(launch["argv"], [str(exe.resolve())])
        self.assertTrue(Path(launch["cwd"]).is_dir())
        self.assertEqual(launch["paths"]["/workspace"], launch["cwd"])

    def test_refuses_unknown_sandbox_paths(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported sandbox path"):
            direct_launch(
                self.profile,
                str(self.workspace),
                str(self.command),
                settings=[(self.config, "/etc/opencode.json")],
                platform="win32",
            )


class WindowsPipeTest(unittest.TestCase):
    def test_windows_send_uses_writer_thread_not_select(self):
        class FakeProcess:
            def __init__(self, argv, **kwargs):
                self.argv = argv
                self.kwargs = kwargs
                self.stdin = BytesIO()
                self.stdout = BytesIO()
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return self.returncode if self.returncode is not None else 0

        process = None

        def fake_popen(argv, **kwargs):
            nonlocal process
            process = FakeProcess(argv, **kwargs)
            return process

        with patch.object(native_runtime, "sys") as fake_sys, \
                patch.object(native_runtime.subprocess, "Popen", side_effect=fake_popen):
            fake_sys.platform = "win32"
            server = native_runtime._AppServer(["opencode"], {}, cwd="/workspace")
            server.send({"jsonrpc": "2.0", "id": 1})
            self.assertEqual(process.stdin.getvalue(), b'{"jsonrpc": "2.0", "id": 1}\n')
            self.assertEqual(process.kwargs["cwd"], "/workspace")
            server.close()


if __name__ == "__main__":
    unittest.main()

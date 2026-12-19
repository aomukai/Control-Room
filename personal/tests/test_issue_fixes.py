"""Regression coverage for the community issue fixes (Windows paths, Bun launch)."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

import acp_runtime
import workspaces
from workspaces import Workspaces
from tests.support import symlinks_available


class BunScriptLaunchTest(unittest.TestCase):
    def test_npm_bun_script_mounts_its_node_modules_and_runs_the_script(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "node_modules" / "@oh-my-pi" / "pi-coding-agent" / "dist" / "cli.js"
            script.parent.mkdir(parents=True)
            script.write_text("#!/usr/bin/env bun\nconsole.log('ok')\n")
            bun = root / "bin" / "bun"
            bun.parent.mkdir()
            bun.write_bytes(b"fake bun")
            bun.chmod(0o755)
            with patch.object(acp_runtime.shutil, "which", return_value=str(bun)):
                command, mounts, prefix = acp_runtime._bun_script_launch(str(script))
            self.assertEqual(command, str(bun))
            self.assertEqual(mounts, [(root / "node_modules", "/runtime/node_modules")])
            self.assertEqual(prefix, ["/runtime/node_modules/@oh-my-pi/pi-coding-agent/dist/cli.js"])

    def test_standalone_elf_is_left_alone(self):
        with TemporaryDirectory() as directory:
            binary = Path(directory) / "omp"
            binary.write_bytes(b"\x7fELF" + b"\0" * 16)
            self.assertIsNone(acp_runtime._bun_script_launch(str(binary)))

    def test_non_bun_script_is_left_alone(self):
        with TemporaryDirectory() as directory:
            script = Path(directory) / "tool"
            script.write_text("#!/usr/bin/env python3\n")
            self.assertIsNone(acp_runtime._bun_script_launch(str(script)))

    def test_bun_script_without_a_host_interpreter_reports_the_dependency(self):
        with TemporaryDirectory() as directory:
            script = Path(directory) / "tool"
            script.write_text("#!/usr/bin/env bun\n")
            with patch.object(acp_runtime.shutil, "which", return_value=None):
                with self.assertRaises(ValueError):
                    acp_runtime._bun_script_launch(str(script))


class WindowsWorkspacePathsTest(unittest.TestCase):
    @unittest.skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_window_path_branch_reads_writes_and_refuses_symlinks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            outside = Path(directory) / "outside.txt"
            outside.write_text("secret")
            (root / "sub").mkdir()
            (root / "sub" / "inside.txt").write_text("old")
            (root / "link.txt").symlink_to(outside)
            spaces = Workspaces([])
            key = spaces.add(str(root))["workspace"]["id"]
            with patch.object(workspaces, "_WINDOWS", True):
                read = spaces.read(key, "sub/inside.txt")
                self.assertEqual(read["text"], "old")
                spaces.save(key, "sub/inside.txt", "new", read["revision"])
                self.assertEqual(spaces.read(key, "sub/inside.txt")["text"], "new")
                created = spaces.create(key, "sub/created.txt", "fresh")
                self.assertEqual(created["revision"], spaces.read(key, "sub/created.txt")["revision"])
                with self.assertRaises(OSError):
                    spaces.read(key, "link.txt")
                with self.assertRaises(OSError):
                    spaces.files(key, "link.txt")


if __name__ == "__main__":
    unittest.main()

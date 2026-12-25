"""Run with PYTHONPATH=personal python3 -m unittest discover -s personal/tests."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from memories import InputError
import workspaces
from workspaces import Workspaces, browse
from tests.support import symlinks_available


class WorkspaceAddTest(unittest.TestCase):
    def test_add_registers_a_new_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            spaces = Workspaces([])
            result = spaces.add(str(root))
            self.assertEqual(result["workspace"]["name"], "repo")
            self.assertEqual([row["id"] for row in spaces.list()], [result["workspace"]["id"]])
            self.assertEqual(spaces.root(result["workspace"]["id"]), root.resolve())

    def test_add_is_idempotent_for_the_same_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            spaces = Workspaces([])
            first = spaces.add(str(root))["workspace"]["id"]
            second = spaces.add(str(root))["workspace"]["id"]
            self.assertEqual(first, second)
            self.assertEqual(len(spaces.list()), 1)

    def test_add_rejects_home_root_file_missing_and_empty(self):
        with TemporaryDirectory() as directory:
            spaces = Workspaces([])
            file_path = Path(directory) / "file.txt"
            file_path.write_text("x")
            for bad in (str(Path.home()), "/", str(Path(directory).anchor or "/"), str(file_path), str(Path(directory) / "nope"), ""):
                with self.assertRaises(InputError):
                    spaces.add(bad)

    def test_add_rejects_overlap_with_protected_root(self):
        with TemporaryDirectory() as directory:
            protected = Path(directory) / "Mycelium"
            protected.mkdir()
            inside = protected / "sub"
            inside.mkdir()
            spaces = Workspaces([], protected_roots=[protected])
            with self.assertRaises(InputError):
                spaces.add(str(protected))
            with self.assertRaises(InputError):
                spaces.add(str(inside))

    @unittest.skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_add_rejects_non_canonical_path(self):
        with TemporaryDirectory() as directory:
            real = Path(directory) / "real"
            real.mkdir()
            link = Path(directory) / "link"
            link.symlink_to(real)
            spaces = Workspaces([])
            with self.assertRaises(InputError):
                spaces.add(str(link))


class WorkspaceVisibilityTest(unittest.TestCase):
    def test_files_and_reads_reach_dotfiles_and_often_ignored_directories(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            (root / ".git").mkdir(parents=True)
            (root / ".git" / "config").write_text("[core]\n")
            (root / "node_modules" / "pkg").mkdir(parents=True)
            (root / "node_modules" / "pkg" / "index.js").write_text("x")
            (root / "build").mkdir()
            (root / ".env").write_text("SECRET=1\n")
            (root / "src").mkdir()
            spaces = Workspaces([str(root)])
            key = spaces.list()[0]["id"]
            self.assertEqual({row["name"] for row in spaces.files(key)},
                             {".git", "build", "node_modules", "src", ".env"})
            self.assertEqual([row["path"] for row in spaces.files(key, "node_modules/pkg")],
                             ["node_modules/pkg/index.js"])
            self.assertEqual(spaces.read(key, ".git/config")["text"], "[core]\n")

    def test_parts_still_rejects_empty_zero_byte_and_non_string_paths(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            spaces = Workspaces([str(root)])
            key = spaces.list()[0]["id"]
            for bad in ("src//file", "src/\x00file", "src\\file"):
                with self.assertRaises(InputError):
                    spaces.read(key, bad)


class WorkspaceFileCapTest(unittest.TestCase):
    def _workspace(self, directory):
        root = Path(directory) / "repo"
        root.mkdir()
        spaces = Workspaces([str(root)])
        return spaces, spaces.list()[0]["id"]

    def test_default_cap_is_256_kib(self):
        self.assertEqual(workspaces.max_file(), 256 * 1024)

    def test_configured_cap_bounds_writes_and_reads_and_names_itself(self):
        with TemporaryDirectory() as directory:
            spaces, key = self._workspace(directory)
            with patch.dict(os.environ, {"CONTROL_ROOM_WORKSPACE_MAX_FILE": "2048"}):
                self.assertEqual(workspaces.max_file(), 2048)
                spaces.create(key, "ok.txt", "x" * 2048)
                with self.assertRaises(InputError) as caught:
                    spaces.create(key, "big.txt", "x" * 2049)
                self.assertIn("2 KiB", str(caught.exception))
                (Path(spaces.root(key)) / "on-disk.txt").write_text("x" * 2049)
                with self.assertRaises(InputError) as caught:
                    spaces.read(key, "on-disk.txt")
                self.assertIn("2 KiB", str(caught.exception))
            self.assertEqual(workspaces.max_file(), 256 * 1024)

    def test_invalid_or_non_positive_cap_falls_back_to_the_default(self):
        with patch.dict(os.environ, {"CONTROL_ROOM_WORKSPACE_MAX_FILE": "0"}):
            self.assertEqual(workspaces.max_file(), 256 * 1024)
        with patch.dict(os.environ, {"CONTROL_ROOM_WORKSPACE_MAX_FILE": "nonsense"}):
            self.assertEqual(workspaces.max_file(), 256 * 1024)


class BrowseTest(unittest.TestCase):
    @unittest.skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_browse_lists_visible_subfolders_only(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "alpha").mkdir()
            (base / "Beta").mkdir()
            (base / "note.txt").write_text("x")
            (base / ".hidden").mkdir()
            (base / "link").symlink_to(base / "alpha")
            result = browse(str(base))
            self.assertEqual(result["path"], str(base.resolve()))
            self.assertEqual([row["name"] for row in result["entries"]], ["alpha", "Beta"])
            self.assertEqual(result["parent"], str(base.resolve().parent))

    def test_browse_defaults_to_home(self):
        result = browse("")
        self.assertEqual(result["path"], str(Path.home()))

    def test_browse_rejects_missing_directory(self):
        with self.assertRaises(InputError):
            browse("/definitely/not/here")


if __name__ == "__main__":
    unittest.main()

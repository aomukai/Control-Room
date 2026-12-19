"""Run with PYTHONPATH=personal python3 -m unittest discover -s personal/tests."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from memories import InputError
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
